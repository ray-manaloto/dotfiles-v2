# PR shipping protocol (dotfiles-v2)

Status: v2, adopted 2026-11-25 after an adversarial (EGM) review of v1.
Applies to every agent-authored change in this public repository.

## Decision

- **Option A**: the lead agent gates, pushes a `wt/*` branch, opens the PR, waits on GitHub events, and merges with the
  owner-sanctioned merge form. Run it with `mise run pr:ship`.
- **Claude Code `/ship` and `/steward` are retired for this repository.** Their unattended watch fetches, merges and pushes
  with `git -c core.hooksPath=/dev/null`, runs only "the project's own fast checks", and so lands code that never passed this
  repository's gates. They stay available for the owner's own ad-hoc use elsewhere.
- **Repository auto-merge is disabled** (`allow_auto_merge = false`). Auto-merge would merge on required CI alone, bypassing
  the local gates and review.
- Hosted Claude Ship (Code Review, PR Steward) is out of scope: the docs restrict it to Team and Enterprise organizations.

## Roles

| Role                                                   | Does                                                                                             | Never                                                                    |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| Lead agent                                             | edits in its own worktree, runs gates, pushes `wt/*`, opens PRs, merges with the sanctioned form | force-push, delete branches, `--auto`, `--squash`, `--rebase`, `--admin` |
| Independent reviewer (fresh subagent)                  | reviews the exact diff read-only, reports verified findings                                      | edits files                                                              |
| Review bots (Greptile, Graphify, CodeRabbit, Repowise) | review once when the PR opens                                                                    | block a merge (advisory; quota-skipped is a pass)                        |
| Owner                                                  | decisions, OAuth sign-ins                                                                        | routine steps                                                            |

Single writer: one agent owns a worktree until its PR merges or closes.

Lane and worker briefs, and any scratch harness a lane builds, set `MISE_AUTO_INSTALL=0` and `MISE_NOT_FOUND_AUTO_INSTALL=0`
(and scope `MISE_CONFIG_DIR` to the scratch directory) before running checks, so a dependency probe can never trigger a live
`mise` install. A stray auto-install, or a cancelled bulk install, leaves unhardened binaries and orphaned staging dirs that
fail host doctor.

Briefs state live-write authority explicitly. When the work could touch a live repository or organization setting (Actions
policy, environment, ruleset), say either "commit only, propose the live call" or "live write authorized". "Implement it" is
ambiguous and has produced live settings without owner approval.

## Steps

1. **Worktree**: `mise run worktree:new <slug>`; commit on `wt/<slug>`.
2. **Gates on the exact head**, in order:
   1. Run `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` on the clean commit. This runs
      `hk check --all` (including full pytest) and repo-scoped `mise doctor project`. It checks hk's effective plan for exclusions, its JUnit result for pytest
      and the clean commit before and after the run, then atomically stores the SHA in the worktree's Git directory.
      The hk pytest step and an unfiltered `py:test` run from the repository root share a per-worktree full-suite receipt
      for a clean commit. Targeted runs such as `mise run py:test tests/test_gate_slot.py` execute independently.
      During shipping, shipkit captures the commit before invoking the local gates. Reuse of a matching combined
      receipt checks the current worktree, hk plan and effective file exclusions again. An ignored local hk
      override or a user configuration that disables required checks invalidates the receipt.
      Pre-push reuses pytest when every outgoing head matches the receipt. Other pushes run the ordinary pre-push
      pytest check in the current worktree. The separate review-receipts step checks each pushed stack commit.
      CI runs its own gates. A new commit or merge requires new evidence.
   2. An independent read-only subagent review of `git diff origin/main...HEAD` (Codex uses the pool below; no Agent tool, as in a fork or
      agy: `mise run review:stage1 --head <sha> [--round N]` runs the headless `claude -p` reviewer and fails unless its
      report holds the block below); fix every CRITICAL, HIGH and MEDIUM finding,
      then re-run 2.1. Every follow-up commit gets a new review round: bots do not re-review. Save the final report as
      `.planning/<PLAN_ID>/reviews/<name>.md` (git-ignored). Its machine-checked part is exactly one fenced block
      tagged ` ```json stage1-findings ` (schema: `schemas/stage1_findings.schema.json`); prose around it is for humans
      and is never parsed for findings. Do not hand-write it: `agy-code-review-guard.py --print-template [--head <sha>]
[--review-report .planning/<PLAN_ID>/reviews/<name>.md]` prints (or, with `--review-report`, writes, never
      overwriting) a valid skeleton for the head. The block holds `{"schema": "dotfiles-v2/stage1-findings/1", "head":
"<40-hex>", "reviewer": "...", "rounds": [{"round": 1, "findings": [{"id": "F1", "severity":
"critical|high|medium|low|nit", "title": "...", "disposition": "fixed|rejected|deferred|open", "file": "<path>",
"lines": [start, end], "files": ["<paths>"], "file_reason": "<iff file is null>", "sha": "<iff fixed: commit or [commits]>",
"reason": "<iff rejected or deferred>"}]}]}`. `--record` refuses the report, naming the JSON path, when: the block is
      missing, duplicated, unterminated, not valid JSON (duplicate keys count) or violates the schema; `head` is not the
      recorded commit; round numbers do not strictly increase; an id repeats within a round or changes severity between
      rounds; a `fixed` sha is not a commit that is an ancestor of the reviewed head, or is a merge commit, or does not
      touch the finding's `file` (below); or a critical/high/medium finding's
      latest disposition (finding ids are stable across rounds; the last round naming the id wins) is not `fixed` or
      `rejected` (`deferred` and `open` do not close one). The guard computes the open count from the block; no
      `Open ...` line is read or needed. Free-text reports (`## Round N`, `- [high] ... -- fixed <sha>`,
      `Open CRITICAL/HIGH/MEDIUM: 0`) are no longer parsed: they are refused with the one-line `--print-template`
      command that writes a valid skeleton. Receipts already recorded are not re-checked.
      **Fixed-sha binding.** A `fixed` finding must say where it was and which commit(s) fixed it, so a citation cannot be
      an unrelated ancestor:
      - Every `fixed` finding names `file` (single file) or `files` (a list, for a cross-cutting fix); exactly one of the
        two. A path is repo-relative at the reviewed head (no leading `/`, `..` or empty parts). With `file`, each cited
        commit must be a non-merge ancestor of the head that changes it. With `files` (1-20 distinct paths, no `lines`),
        every listed path must be changed by at least one cited commit and every cited commit must change at least one
        listed path.
      - `"file": null` is allowed only on a fixed **low/nit** finding (plus a non-empty `file_reason`; each cited commit
        then only has to change some file), and on rejected/deferred/open findings of any severity. A fixed
        critical/high/medium finding may not use it (a null file plus any on-branch commit closed a blocking
        finding with a sentence, so the location is the evidence). Name the `file`, or list every touched path in `files`.
      - `sha` is one commit or a list (a fix spread over commits); every listed commit must touch `file`.
      - Renames: a commit counts when `git diff-tree -M` shows `file` as either the old or the new path, or when the
        commit is in `git log --follow <head> -- <file>` (so a fix made before a later rename still counts when `file`
        is the head-time path).
      - `lines` (`[start, end]`, optional, 1-based, in `file` as the reviewer saw it) is best effort: the file touch is
        the hard rule. When given, at least one cited commit must have a pre-image hunk (`git diff-tree -p --unified=0`,
        old-side line numbers, because the reviewer read the code before the fix) within 20 lines of the range. Commits
        that add the file or touch it only through a `--follow` rename chain have no pre-image and never satisfy `lines`.
      - When `origin/main` (or `origin/master`) exists and the head is ahead of it, every cited commit must be on the
        branch (not an ancestor of the merge-base), so a months-old commit that happens to touch the file cannot be cited. The check is skipped when no `origin/main`/`origin/master` ref exists or the head is already on it. Intervening commits
        shift line numbers, which the 20-line slack absorbs; omit `lines` when it would not. A fix made before a later rename can satisfy `lines` only by citing the pre-rename path.
        Reports in the earlier #248 format (a `fixed` finding without `file`) are refused with a migration message that
        points at `--print-template`; so is a fixed critical/high/medium finding with `"file": null`.
      **Research gate (`research`, required).** The block carries a top-level `research` array, the
      machine-checked form of the `Research checked:` line. Each entry is `{"route", "query", "result", "note"}`:
      - `route`: all eight must appear exactly once: `local` (repo files/docs), `history` (session/git history),
        `openwiki`, `ctx7` (Context7 via the `ctx7` CLI), `exa`, `firecrawl`, `last30days`, `github`
        (issues/PRs/discussions/code). Extra routes you ran may be added (`^[a-z0-9][a-z0-9_-]{0,39}$`).
      - `result`: `used` (informed the work), `no-hit` (ran, nothing relevant), `failed` (errored), or
        `not-applicable` (cannot bear on this change).
      - If any last30days source degrades, keep its actual result and start its note with
        `Degraded:` and the source error. A failed run or a note marked degraded requires a
        `browser-browse` entry before every other browser route. If the harness cannot load Browse, record why with
        `not-applicable` and a `Load blocker: <reason>` note on that entry, then add the browser route actually attempted. In the owner's Chrome profile, use Browse MCP first, Claude in Chrome second where available,
        then `agent-browser --cdp`. Visit X/Twitter, Hacker News,
        Reddit, Discord and GitHub issues, PRs and discussions. Record the query, sites or
        public permalinks visited and outcomes. Keep private channel names and links out of
        public reports. Use `failed` with the actual blocker for an unsuccessful browser
        attempt. Only hand login, consent or CAPTCHA steps to the owner. For example:
        `Research checked: … last30days used (Degraded: Reddit HTTP 402), browser-browse used
        (visited Reddit search and GitHub issues; …), …`. See the `last30days-browser-fallback` skill.
      - Rules: at least one of the eight canonical routes is `used` (reading the files you changed counts: `local`); `used`/`no-hit`/`failed`
        need a `query`; `failed` and `not-applicable` need a `note` (the error and what you did instead, or why the
        route cannot bear on this change). So a docs-only or tiny change is `local` used plus seven one-line
        `not-applicable` entries; an all-`not-applicable` list is refused. `--print-template` emits every route with
        `"query": "TODO", "result": "TODO"`, and the guard refuses a `TODO` until it is replaced. A report with no
        `research` is refused with a migration message pointing at `--print-template`. The guard checks the
        report is complete, not that the research was thorough; the reviewer and PR body are still where quality is judged.
   3. Record Stage 1 (`agy-code-review-guard.py --record --review-report .planning/<PLAN_ID>/reviews/<name>.md
--summary ...`) and Stage 2 (`--verify --run ... --proof ... [--red-run ...]`; the `--run` command must exit 0, and a
      failed `--verify` records nothing). The pre-push `review-receipts` step refuses the push otherwise (see Enforcement).
   - **Stage 2 must be able to fail.** A receipt from a command that cannot exit non-zero proves nothing, so `--verify`
     classifies each `--run` before running it, in three tiers:
     1. *Refused* (obvious always-0 shapes, heuristic): a tail of `|| true` / `; exit 0` / `; true` / `&& true`; a
        pipeline ending in `tail|head|tee|cat|wc|sort|true` without `pipefail`; a bare `true`/`:`/`exit 0`/`echo`; `set
        +e` with no later `exit`; or `bash <script>` / `./<script>` whose source has no active `set -e`, no
        `exit <non-zero>` / `|| exit` / `return <non-zero>` and ends in `exit 0`/`true`/`:`/`echo`/`printf`.
     2. *Accepted as is*: a recognised verifier as the last `&&`/`;` segment (`pytest`, `python -m pytest`, `unittest`,
        `ruff`, `ty`, `shellcheck`, `hk check`, `mise doctor`, `cargo test`, `go test`, `jouet test`, `test`, `grep`,
        `diff`, ...; `uv run`/`env`/`python -m` prefixes are peeled), or a script with a failure channel.
     3. *Everything else* (`python3 tool.py`, `mise run x`, a script with no failure channel but a propagating last
        command) needs `--red-run "<cmd>"`: the same check against a known-bad input. It runs first, must exit
        **non-zero**, differ from every `--run`, run the same program as an opaque `--run`, and is stored in the receipt
        (`verification.red_run`). It is a reviewable red/green record, not a proof: flags such as `--exit-zero` or
        `--collect-only` on a recognised verifier are not inspected. This is the
        red/green requirement; tiers 1-2 are the cheap guard against the common mistakes.
     The classification is a heuristic on the command text (quotes and comments are masked) and one script file, not a
     proof; only the last `&&`/`;` statement is judged, so an earlier failing check is not caught; the reviewer still reads
     the proof.
3. **Ship**: `mise run pr:ship [--title T --body-file F]`. The task is re-runnable and reads state before every step:
   preflight (`wt/*` branch, clean tree, repository auto-merge off, no auto-merge request on the PR) → local gates → push →
   find or open a draft PR → verify the local Stage 1 receipt for its head → mark ready → wait → bot sweep → verdict.
   Plain docs can pass the push hook without receipts. Promoting a newly opened draft still requires its
   exact-head Stage 1 receipt, including for docs. Other harnesses keep their independent Stage 1 review.
   Drafts run the normal CI path classification and required checks on open and update. OpenAI review runs on
   non-draft open and ready-for-review events. Batch review fixes into one push per reviewed head.
   Managed Claude settings deny every direct push (`Bash(* push *)`
   and `Bash(* push)`), matched on the Bash command text: keep the standalone word `push` out of the `pr:ship --title`
   argument (put detail in the body file), or the deny blocks the `pr:ship` call itself.
   **Receipt gates** (run by `tasks/pr/ship` through `tasks/py/pr_ship_receipts.py` before `shipkit pr ship`; `--skip-local-gates` does not skip them; they only judge a `wt/*` branch that already has a receipt, otherwise the pre-push `review-receipts` step refuses as before):
   - For the standing agy reviewer, write `<slug>-<sha8>.json` in `$HOME/dev/tmp/agy-review-queue/`.
     Include `worktree`, full `sha`, `base`, `plan_id`, `requester_tab` and `brief`. All Codex pre-push
     reviews go to the two standing agy tabs. Each handles up to three requests concurrently. Discover
     the live tabs and ring an available reviewer's one-line doorbell. Before starting, the reviewer
     atomically renames the request to `<slug>-<sha8>.claimed-<tab>.json`, checks HEAD, writes
     `.planning/<plan_id>/reviews/agy-stage1-<full-sha>.md` and returns a sibling `<slug>-<sha8>.result.json`
     with the verdict, full 40-character `sha`, report path and severity counts. Promotion and merge both
     check the full SHA, the recorded report digest and its full-SHA path. A legacy PASS requires a fresh review.
     Record the passing pool report with its original filename. Promotion requires a review of the current head,
     including after a clean merge. If the request remains unclaimed for **over 30 minutes**, the shepherd may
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
   - *Stale receipt after a merge*: when HEAD has no Stage 1 (or no Stage 2) receipt but an ancestor does, which is normal right after `git merge origin/main`, `pr:ship` refuses up front. When every commit after the receipt's head is a clean merge of `origin/main` (no merge-only conflict resolution), it prints the exact commands: bump the report's `head` (`perl -pi -e 's/<old>/<new>/g' <report>`), `--record --review-report <path> --summary '<recorded summary>'`, and `--verify --run '<recorded run>' [--red-run ...] --proof ...`, reusing what the receipt stored. When this branch has any non-merge commit (or a merge with its own changes) after the receipt's head, it prints no bump command and says a fresh review round is required, because a bumped `head` would attach the old verdict to unreviewed code. A docs-only branch the pre-push step passes is not refused.
   - *Empty Errors table*: refuses when `.planning/<PLAN_ID>/task_plan.md` has no data row under `## Errors Encountered` and either the recorded `stage1-findings` JSON lists a critical/high/medium finding in any round, or the branch has more than 3 non-merge commits after its first. The message names the file and says to add a row; a clean first-round review with an empty table passes. Only the JSON block is read, never the prose.
   - *PR head lag after a push* (fixed; learn proposal `prop-1ee41ada06cc`): GitHub can still report the old PR head right after a push, which used to refuse with `#N head is X, expected Y`. `shipkit` 0.1.2 converges the head event-driven (`--head-wait`, accepts 1-600 s, default 60 s) and logs the wait; `tasks/pr/ship` passes `--head-wait 300` (override with `--head-wait <seconds>`) and refuses a `shipkit` that lacks the flag. A genuinely moved head (someone else pushed) still exits 3 after the wait. `pr:finish` and `pr:land` do not call `shipkit pr ship` and need no wait.
4. **Wait** (inside `pr:ship`): a directly gated `mise run gate:slot -- mise run pr:ship` releases its lane when the push
   succeeds, including when the remote branch is already up to date. Shipping reads the required checks for the head commit, runs
   `gh event listen --resource <PR> --event ...check_suite.status.changed.v1,...head.changed.v1,...state.changed.v1 --timeout 10m`,
   then reads state again. Events are not replayed, so state is always re-read after a wait or timeout. The task stops on a
   red required check (exit 1), on a moved head (exit 3), after `--max-waits` (exit 2; re-run to resume), or when the GitHub
   API fails three times in a row (exit 4). It refuses up front (exit 3) when a workflow that produces a required check is
   `disabled_manually` or `disabled_inactivity` (such a check can never start), and a required check with no check run on the head
   after the waits is reported as `NOT STARTED`, distinct from a failed one. No sleep loops; if event streams are unavailable it falls back to a 60 s re-read.
5. **Bot sweep**: read every bot line comment once; fix real findings by going back to step 2. At most three pushes for one
   cause; after that, report to the owner.
6. **Merge** after `pr:ship` prints READY: re-run `hk check --all` on that exact head with a clean tree, then
   `gh pr merge N --merge --match-head-commit <sha> --author-email <owner noreply>` (the form the owner's auto-mode policy
   allows; `pr:ship` prints the exact command with the owner's GitHub noreply address). A moved head makes the merge fail closed.
   **`pr:finish` reference** (the lead's single command for steps 6-8 instead of running them by hand):
   `mise run pr:finish --pr N --sha <full sha> (--proposals <file.json> | --no-new-proposals --reason <text>) [--dry-run]` runs steps 6-8
   from the task worktree under mise's `python3`. Before it merges it checks, in order: local `HEAD == --sha` with a clean tree; PLAN_ID (from the
   worktree's `mise.local.toml`, ahead of the environment); PR head, required checks and `MERGEABLE` (a short bounded re-read while GitHub says
   `UNKNOWN`); unaddressed bot comments on both `/issues/N/comments` and `/pulls/N/comments` (refuses unless each id is in `--ack-comments`);
   the OpenAI review disposition for the exact sha; and every learn input (task_plan.md path, `--plan-error-ref`, `--reason`, `--closes-proposal` ids).
   The OpenAI gate reuses a completed review, waits for an active one, or dispatches `openai-pr-review.yml`
   on trusted main with the PR number and expected SHA, then waits via `gh:watch-run`. Dry runs are read-only.
   If a dispatched review fails transiently, retry the same run with `gh run rerun <run-id>` and repeat `pr:finish` for that head.
   A queued or in-progress review has no override. The gate refuses open critical/high/medium
   or untriaged findings unless `--allow-openai-findings --openai-review-reason "<20+ chars>"`, and refuses a failed or missing run unless
   `--skip-openai-review --openai-review-reason "<20+ chars>"`; an override is appended to the review notes. Docs-only (the workflow's `paths:` filter, which
   still reviews `AGENTS.md`, `SKILL.md` and `CLAUDE.md`), fork and private cases skip cleanly.
   Before any merge or ledger write it refuses when the PR has no usable commit timestamp (`pr:land`'s review window cannot be computed; `--dry-run` warns).
   It then merges with exactly the sanctioned command (skipped when the PR is already MERGED at the same sha), records each proposal and the review
   (computing `plan-sha256`, passing the absolute `--plan-path` and `--repo-root`; a review already recorded that `pr:land` would accept (same `plan_id`, a finished outcome, timestamp at or after the PR's first commit) is not recorded
   twice, and after recording it re-checks that predicate and stops before `pr:land` if it fails), runs `learn:mark --status shipped` with the merge sha for each `--closes-proposal <id>`, runs `pr:land`
   and prints the merge sha and the main checkout's branch and head. The repository comes from `gh repo view` (or `--repo`). `--dry-run` runs the read-only checks, prints the OpenAI verdict, turns each refusal into a warning and prints the rest.
   A re-run after a late failure skips the merge and the gates, and does not record the review twice.
7. **Learn**: run the `post-task-learn` skill for the worktree and record its review
   (`mise run learn:record-review --worktree-slug <slug> --plan-id <PLAN_ID> ...`, `no_new_proposals` with provenance when
   nothing survives). The retro is this step: corrections, failed attempts and bot findings become ledger proposals.
8. **Land** (no owner prompt): `mise run pr:land` from the merged worktree. It refuses unless the PR is MERGED at the
   worktree's exact head, the tree is clean and the learn review from step 7 is recorded; then it fast-forwards the main
   checkout, checks the merge commit is on `main`, runs `mise deps uv` there when `mise deps uv --explain` reports the
   `.venv` stale after a `uv.lock` or `pyproject.toml` change (bounded, warn-only, so `py-deps-fresh` passes on the next
   hk run), removes the worktree and its `wt/*` branch with `worktree:rm`, runs `learn:heal --check`, and runs the full live
   `mise doctor project` (host scope) on the merged `main`, printing its summary; a failure there only warns, because the land
   already happened. It also prints the warn-only `roadmap-drift` lines (a `ROADMAP.md` "Remaining:" entry naming a path now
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
   (`shipkit herdr tidy --apply --cwd`); a working agent, a plain shell and the terminal running `pr:land` are never closed. Verify the
   change is live afterwards. For tabs left by worktrees landed some other way, `mise run herdr:tidy` lists finished agent
   tabs whose folder is gone, and `--apply` closes them (`--keep a,b` protects named tabs).
   Plans that landed before `plan_close.py` existed stay open: `mise run pwf:landed-audit` (read-only, one `gh pr list`) buckets every
   main-checkout `.planning/<PLAN_ID>` as `closed`, `merged-open`, `unmerged`, `unknown` or `carried-forward`. `merged-open` needs a MERGED PR
   from `wt/<slug>` or `agent/<slug>` (slug = PLAN_ID minus its date prefix) merged on or after the plan date, newest for that branch, whose merge
   commit is on `main` and whose branch has no newer unmerged commits; a name alone, a shared slug (archived plans count) or an unverifiable merge is `unknown`, and a blocked or deferred phase is `carried-forward`. `--apply` (main checkout, branch `main`) runs
   `plan_close.py` and `set-active-plan.sh --archive <id> --yes` for `merged-open` plans, and only the archive for a `closed-unarchived` plan (closed, a `Landed: PR #N merged <sha>` line in `progress.md`, verified merged PR), so a failed archive is retried by the next run; it skips a plan whose worktree still exists.
   The warn-only doctor check `landed-plan-open-phases` prints a WARN for each `merged-open` or `closed-unarchived` plan and skips when `gh` is offline.
   Last, `pr:land` triggers the background lock-step sync of the new `main` to every target (see "Lock-step sync" below); it never blocks the land.

## Lock-step sync

Decision D20: every merged change reaches every target (the Mac host, `pc`, the `mac` and `pc` containers and the `vm`) and
is verified, with no manual step. `pr:land` triggers it as its last step (`tasks/py/lockstep_sync.py trigger`); it never
blocks and never fails the land. `mise run sync:all` runs the same sync by hand and is idempotent.

- **What it runs:** per target, concurrently with a buffered log each: `mac` runs `host:trust`, `reviewer_plugins.py sync`, then
  `mise -C ~ dot status`; `pc` is `pc:sync`; `ctr-pc` and `ctr-mac` are `container:sync --target <t> --ref main`; `vm` is
  `vm:sync --ref main`; each ends with `env:doctor --target <t>`. When the mise pin changed since a target's last sync
  (the digest-pinned `FROM` line, both `min_version` lines and the `PACKSLIP_*` pins), that target runs its `*:up` first.
  Container sync also checks the live development container against the runtime settings for the selected revision. Drift triggers one guarded
  `container:up` and sync retry, and the live doctor verifies the resulting policy. Use the pause switch below
  for a container with active work before landing a policy change that requires recreation.
  Exit is fail-closed: a target that left no result counts as failed.
- **Coalescing:** `pr:land` marks a dirty file and starts at most one detached runner (a kernel `flock` on
  `runner.lock`, no plist or crontab). The runner claims the marker by atomic rename, so three rapid lands give exactly two
  syncs (the running one plus one against the latest `main`). When the checkout has `gate:slot`, only
  the triggered `ctr-mac` target takes a lane, and only for `container:up`. Other targets can finish even
  if admission fails. If a Mac image builds but setup fails, lockstep retains its verified build metadata
  and retries setup with the same immutable image while its inputs still match.
- **Main CI gate:** only a sha whose `ci.yml` push run on `main` (found by `head_sha`, read-only `gh api`) concluded
  `success` is synced. Running, queued or missing: wait, coalescing to the newest sha. Cancelled by a newer merge: wait for
  the newer sha. Red or timed out (`DOTFILES_LOCKSTEP_CI_TIMEOUT`): write a `skipped` receipt and a loud warning, no sync.
  `DOTFILES_LOCKSTEP_REQUIRE_CI=0` bypasses the gate and the receipt records `ci_gate: bypassed`. The runner passes the
  verified sha as `run --sha`; `run` exits 76 without syncing when `origin/main` has moved since.
- **Receipt and state:** `~/.local/state/dotfiles-v2/lockstep/` (`$XDG_STATE_HOME`): `last.json`, `last-success.json`
  (a full `ok` sync of all five targets on `main` only), `receipts/<run_id>.json` (schema `schemas/lockstep_receipt.schema.json`)
  and per-run logs. `pc:sync`, `container:sync` and `vm:sync` take `--sha <40-hex>` and the runner passes the verified sha to
  each: the leaf checks out exactly that commit (it must be an ancestor of `origin/<ref>`, else the leaf fails closed; a checkout already past it, e.g. after `*:up`, stays put), even
  when `origin` has moved on; without `--sha` they track the branch tip as before. Status `synced-unverified` is the
  defensive path: the main checkout the `mac` target syncs from is not at the verified sha (`synced_sha` names it; receipt
  note only). A moved `origin/<ref>` just re-dirties the marker so the runner CI-gates and syncs the newer tip. Read it with
  `mise run sync:all --status`.
- **Pause switch:** `mise run sync:hold --on [--targets pc,ctr-pc] [--reason ...]` (default `pc` and `ctr-pc`, which drives
  docker on the `pc` host) holds those targets while the rest proceeds; the receipt is `partial` and `HELD` is reported.
  `--off` clears it. A bare `touch <state>/hold` or `DOTFILES_LOCKSTEP_HOLD=1` does the same.
- **Doctor:** the warn-only `lockstep-sync` check warns when the last all-target sync is more than
  `DOTFILES_LOCKSTEP_MAX_MERGES` (3) merges or `DOTFILES_LOCKSTEP_MAX_HOURS` (24) hours behind `origin/main`, when a target
  failed, when a target is held, or when a pending sync has no runner. `pr:land` prints the same lines before it triggers the next sync. It
  stays silent on a host that never ran `sync:all`.
- **Auto trigger (event source):** nothing has to land through `pr:land` any more. The `sync-watch` pitchfork cron (every
  5 minutes, `unix/home/.config/pitchfork/config.toml`, Mac host) runs `mise run sync:watch`: one `git ls-remote origin main`;
  when `main` moved it appends a `dev.dotfiles-v2.main.changed` event (CloudEvents JSON: `data.sha`, `data.previous_sha`) and,
  unless that sha is already the last all-target success, calls `sync:all --trigger` (coalesced, CI-gated). The
  `sync-watch-fallback` cron (every 2 hours) also retriggers when the last success still differs from `main`, which retries a failed
  run. `mise run sync:now` is the on-demand one-liner (`sync:watch --force`). `gh event listen` only streams pull-request
  resources, so it cannot see a push to `main`; a GitHub webhook needs a public ingress and a secret (owner step, not done).
  Subscribe without touching the producer: `tail -F ~/.local/state/dotfiles-v2/events/events.jsonl`, or drop an executable in
  `~/.config/dotfiles-v2/hooks/dev.dotfiles-v2.main.changed.d/` (or `all.d/`); it gets the event JSON on stdin, a 30 s limit, and
  a failing hook never blocks the sync (`tasks/py/event_source.py`; the harness release watcher reuses `emit()`).
- **Known limits (follow-up):** remote target HEADs are not probed (the pinned leaf is trusted, `synced_sha` is run-level); a manual
  `sync:all` pins nothing and takes neither the runner lock nor a gate slot.

## Stacked pull requests

Use a `wt/*` branch for each layer. Ship the bottom layer to main first. After its branch is available on origin,
fetch it and review the next layer with `mise run review:stage1 --head <sha> --base refs/remotes/origin/wt/<parent>`.
Record Stage 1 and Stage 2 on that exact head. Give each layer a distinct report path when working in one checkout.
Run `mise run pr:ship --base wt/<parent>` from the upper branch. Its receipt preflight counts only commits beyond
that parent. Regular pull-request CI runs on both main and stack bases with read-only permissions.

The lead can finish the upper PR with `pr:finish --base wt/<parent>` and the usual head, learn and comment arguments.
Finish checks the expected base and the configured CI jobs. The privileged OpenAI review workflow runs only on
main-targeting PRs. Finishing into a parent retains the worktree and defers land. After the upper merge, fast-forward
the parent, review and verify its new head, then ship it before finishing into main.

Use ordinary parent-targeting PRs for this sequence. GitHub merges a native linked upper together with all lower
layers. The upper finish gate checks for native membership immediately before merging. Coordinate unstacking with
the stack owner, verify each parent and re-ship the standalone PRs if the gate reports native membership.
Serialize PR retargeting with finish. GitHub's single-PR merge checks the expected head atomically. Finish also
re-reads the base immediately before the request, but GitHub offers no atomic expected-base condition.

## Shared gate slots

Heavy gates (`hk check --all`, `py:test`, `mise doctor project`, `pr:ship`, `pr:finish`) share the host with every other
agent, so each runs while holding a lane: `mise run gate:slot [--timeout N] [--label X] -- <cmd> [args...]`.
Do not write per-agent wrapper scripts. `gate:slot` is a thin facade (`tasks/gate/slot` maps the flags,
`tasks/py/gate_slot.py` does the work) over an inherited kernel `flock`, the building block the research chose over
home-built mkdir slots, `heavy`, `nlock`, `pueue` and mise lock pools (all of which admit a replacement while an orphaned
gate still runs after their launcher dies).

- **Lanes:** `s1.lock`, `s2.lock`, `s3.lock` under `$DOTFILES_GATE_SLOTS_DIR` (default `~/dev/tmp/gate-slots`, outside any
  checkout). The first gate creates the directory with mode 0700 on each host or guest. Status is read-only. Never unlink or
  recreate a lock file: the lock lives on the inode. Tests use a temp dir.
- **Capacity:** the gate measures Mac performance cores (physical cores on Intel) or reserves half of Linux
  `nproc` for gates, leaving room for the hub, embedding and runners. Allow one lane per two budgeted CPUs,
  at least one and at most three. Linux divides the budget by the host lane limit. On the 8P+4E Mac a new suite
  starts with six, four or two workers when zero, one or two sibling lanes are occupied. Running suites retain
  their startup budget. An explicit smaller `PYTEST_XDIST_AUTO_NUM_WORKERS` caps either calculation.
  Outside a gate the project defaults to six workers.
  On the 24-thread remote host it gives three with four workers each. The runner containers in the organization's
  shared group have separate CPU and memory quotas and no host lane mount. The current lint job runs on hosted Ubuntu. Host-side wrappers
  coordinate local gates. Runner provisioning and routing follow the separate runner decision in issue #395.
- **Admission:** the holder count is the primary limit. A free lane admits under the pressure limits (`flock(LOCK_EX | LOCK_NB)`).
  The 1-minute load average is no longer a gate: it counts runnable threads whatever their nice level or QoS, so a
  deprioritised multi-hour compiler build kept it near 130 on the 12-core Mac and starved every gate behind absolute
  thresholds (60/30/20) that were never normalised per core (the #320 merge waited over 20 minutes). Admission is refused
  only while a pressure signal is over its limit: Linux PSI `some avg10` for CPU (`DOTFILES_GATE_PSI_CPU_MAX`, 90) and
  memory (`DOTFILES_GATE_PSI_MEM_MAX`, 25) from `/proc/pressure`, and the macOS `kern.memorystatus_vm_pressure_level`
  (`DOTFILES_GATE_MEMLEVEL_MAX`, 4 = critical; level 2 "warn" is routine on a busy Mac). macOS also requires at
  least 8% idle plus nice CPU time (`DOTFILES_GATE_CPU_AVAILABLE_MIN`, sampled from Mach CPU ticks at 200 ms intervals for up to two seconds).
  The 8% floor reserves roughly one of the measured Mac's twelve cores. Linux PSI measures stalls across scheduling
  priorities, so a low-priority task can still contribute. After acquiring, the signals are read again and a tripped lane is closed at once, so a
  waiter never holds a lane while waiting. Retry after `DOTFILES_GATE_POLL` seconds (default 10) with 50% jitter.
- **Never wait blindly:** a waiter prints, at once and then every `DOTFILES_GATE_STATUS_EVERY` seconds (60), why it waits
  (the tripped signal or `all lanes busy`), the signal values, and what holds each lane with its age. The wait is bounded by
  `--timeout N`, else `DOTFILES_GATE_MAX_WAIT` (default 1800 s; `0` tries once): on expiry the command never runs,
  exit 75, and the message names the holders and the remediation.
- **Deprioritise background builds:** start a configured host compiler build with `mise run bg:heavy -- cmake --build <build-dir>`. On macOS the task uses
  `taskpolicy -b` plus nice 19. On Linux it requests a `systemd-run --user --scope` with minimal CPU/IO weight and a 25% soft memory limit.
  Without a user systemd scope it uses nice 19 and adds `ionice -c3` when available.
  Measured on the Mac host at load 117: `taskpolicy -b` (strict background QoS) did not run even `echo` within 100 s, so the
  lead can select `DOTFILES_BG_QOS=utility` for a build that needs to make progress during sustained foreground work.
- **Lead grant:** `mise run gate:slot --grant "<reason, 20+ chars>" --label "$PLAN_ID" --max-uses 1 --ttl 900` records a single-use, 15-minute grant for the matching label in
  `<slots dir>/bypass-grants.jsonl`. A grant may waive the CPU threshold. Each use still acquires a lane and obeys
  memory pressure limits and the worker budget. After admission checks pass, one ledger entry consumes the grant
  and records the lane, label, command, reason and expiry. A refused admission or failed append leaves the grant
  available until expiry. The gate prints successful use on stderr. Agents share a local OS account. Only the lead is authorized
  to issue a grant, and the lead reports each grant to the owner. The ledger records the OS account and reason.
  `--status` shows the active grant. `--revoke` appends a revocation and preserves history. The detached lock-step
  sync runner records failed admission in its normal receipt.
- **Hold:** the winner marks the descriptor inheritable and `exec`s the command, so no launcher stays alive and the gate
  process itself owns the lock. The kernel frees the lane when the last process holding that open file description exits,
  including after `SIGKILL`. There is no owner token, no pid check and no reaping. Killing the launcher while gate work
  is still running keeps the lane busy for exactly as long as any inheriting descendant lives.
  A directly gated `pr:ship` holds the lane through local gates and the Git pre-push hook, then explicitly unlocks it on
  successful push. Other worktrees can use the lane during the remote CI wait. A ship nested inside another gate keeps
  the outer command's lane for its usual lifetime.
- **Disk guard (exit 73):** a gate never starts while the data volume is at or above the fleet registry's `disk_fail_percent`
  (95%), the threshold `fleet:status` and the `disk-pressure` doctor check use. Waiting frees nothing, so it refuses at once with the
  free GiB and the `host:reclaim` remediation; a lead grant does not waive it. `--status` shows the disk use. `roll:start --apply`
  refuses the same way before resuming any agent (2026-12-02 disk-full incident).
- **Fail closed (exit 70):** an unreadable operating-system pressure signal, a missing or inaccessible lock dir, or any open/flock error
  other than "busy". A command that is not found exits 127 before taking a lane (a late exec failure: 127 not found, 126 not executable);
  a usage error exits 64 and a timeout 75.
- **Status:** `mise run gate:slot --status` takes no lane and writes nothing (it never creates the lock dir): each lane is probed with a non-blocking shared `flock`, so
  busy/free is the kernel's answer. The one-line label in the lock file (pid, who, start time, command) is advisory: a busy
  lane without one prints `held, owner unknown`, a label on a free lane is ignored, and holder pids come from `lsof` (`--status` says so when `lsof` is missing or fails). A probe holds a shared lock for microseconds, so a concurrent acquirer can see a free lane as busy once; it falls to the next lane or retries after the poll, never over-admits.
- **Nested calls:** the outer holder exports `DOTFILES_GATE_HELD=<lane>:<fd>`. An inner `gate:slot` is admitted only when
  that fd is open on the lane's lock inode (same device and inode) and a non-blocking `flock` on it succeeds, so it
  really is the holder. An environment marker alone never admits a job; a stale marker is dropped and a lane is
  acquired normally.
- **Limits of the mechanism:** programs that close every extra descriptor (`close_fds=True` workers), detached or
  daemonised children, proxy exits, VM resets and remote disconnects can end ownership early; a long-lived child that
  inherits the descriptor can keep a lane busy longer than intended. One lock authority serves one physical host (the Mac
  host outside Docker and Tart; `pc` around its own container gates). Keep coordination on that host, including for jobs
  started elsewhere.

### Measured on the Mac host (2026-12-01)

- **`mise doctor project`, drained naturally:** the lane was free the moment the gate exited, also when doctor started its
  own pitchfork supervisor (isolated `PITCHFORK_STATE_DIR`). The supervisor daemonises without the descriptor, so pitchfork
  is not a lane holder and needs no exception. The unidentified post-doctor holder in the research kill trial was the
  doctor's orphaned check subprocesses (for example `shipkit worktree audit --doctor`, which `lsof` showed holding the lane
  for about one second after the doctor process was killed); that is the intended behaviour.
- **Cancel drains the pytest family:** `SIGINT` and `SIGTERM` sent to the outer `mise run gate:slot -- mise run py:test`
  (and `SIGINT` to its process group) ended the whole `uv run pytest -n auto` family; the lane freed at the moment the last
  descriptor holder (`mise`, `uv`, the pytest controller) exited, never before, after 0.06 s to 7.7 s depending on how
  long pytest took to unwind. Measured exception: xdist workers start with `close_fds=True`, so they do not hold the lane.
  Their final exit came 0.16 to 0.17 s after the lane freed in two of three runs; a gate admitted in that window overlaps
  dying workers that are already shutting down.

## Enforcement

Until 2026-11-28 these steps were voluntary in Claude and Codex: the receipt guard ran only as an agy hook, and nothing
stopped a bare `git push`; PRs #180–#187 skipped `pr:ship` and the subagent review. Three guards now hold the line:

- **hk pre-push `review-receipts`** (`agy-code-review-guard.py --check-push`) reads git's pushed refs. For each
  `refs/heads/wt/*` head it accepts `pr:ship` (`DOTFILES_PR_SHIP=1`, set on its own push) and the managed
  `gh stack push` / `gh stack submit` commands. Stack updates must create or fast-forward matching `wt/*` refs.
  Every head in a stack push and every upper layer shipped with `pr:ship --base` requires a Stage 1 receipt for that
  exact SHA carrying an unchanged `--review-report` that names it, and a passing Stage 2 receipt with at least one
  `--run` command. A layer can undo a parent's code change and appear empty against main.
  For ordinary main-targeting pushes, the guard exempts a branch whose
  changed paths (against `merge-base origin/main`, renames listed on both sides) are all plain docs (`.md`, `.rst`, `.adoc`, `.txt`,
  ...). Never agent instructions, which are reviewed: `AGENTS.md`, `AGENTS.override.md`, `CLAUDE.md`, `CLAUDE.local.md`, `CODEX.md`, `GEMINI.md`, `SOUL.md`, `SKILL.md`, `copilot-instructions.md`, `*.instructions.md`, `*.prompt.md`, anything under `.agents/`, `.claude/`, `.codex/`, `.cursor/`, `.gemini/`, `.github/`, `.hermes/`, `.opencode/` or `.zcode/` at any depth, and anything in a `skills/<name>/` folder; paths are matched relative to the repo root), and the owner's own push with `DOTFILES_OWNER_PUSH=1 git push ...`. With no merge base the push is reviewed.
- **dcg `custom.ship_protocol`** (`unix/home/.config/dcg/packs/ship-protocol.yaml`) stops agents in every harness from
  skipping push hooks (`--no-verify` and its abbreviations, `HK=0`/`HK_SKIP_*`, `-c`/`--config-env` for
  `core.hooksPath` or `hook.*` on a push, `GIT_CONFIG_COUNT/KEY_n/VALUE_n/PARAMETERS`, any non-read
  `git config` of `core.hooksPath` or `hook.*`, a push with git pointed at another config through
  `GIT_CONFIG_GLOBAL/SYSTEM/NOSYSTEM`, `HOME` or `XDG_CONFIG_HOME`, and `push --no-verify` aliases) and from setting
  either marker by hand. The pre-push hooks are `hook.*` entries in `~/.gitconfig`. dcg screens the agent's own command line, so `mise run pr:ship` still pushes, and the
  owner's terminal is not screened. `gh pr create` stays allowed (other repos need it); in this repo a PR needs a pushed
  `wt/*` branch, which the pre-push step gates.
- **Pre-push parity:** every step of `fastSteps`/`checkSteps` in `hk.pkl` must be in `hooks["pre-push"]` or in the `prePushExcluded` map (step name to reason); anything else makes the config fail to evaluate, so `hk validate` and every hook name the step. Parity is per leaf: a Group counts as one `group/sub-step` key per member, so a sub-step added to a wired group that pre-push lacks fails naming `group/sub-step`, and an excluded group (`hygiene`, `mise`, `shell`, `tombi`, `rumdl`) must list its current members in `prePushExcludedMembers`, so a new member forces a decision (list it as excluded, or wire the group). A pre-push step carrying `profiles`, `profile_condition`, `condition`, `step_condition` or `allow_failure` is refused too, because hk would skip it or let it fail silently. The ship-protocol doctor check additionally holds the three safety gates (`review-receipts`, `betterleaks-commits`, `private-paths-outgoing`) to an allowlist: every evaluated field of each must equal its per-step `GATE_INERT_BASELINE` entry (the required check, stdin, env and exclusivity as wired, plus hk's inert defaults), so any other field (`condition`, `glob`, `check_diff`, `prefix`, `shell`, `env`, `depends`, `fix`, `allow_failure` ...) is refused naming the step and field. `doctor_checks.py gate-baseline [--check]` regenerates (prints one pasteable `GATE_INERT_BASELINE = {...}` literal) or verifies every gated step against the pinned hk and fails if any one differs; `--step <name>` limits it to one step, and an hk bump runs that one command. The same doctor also refuses every other hk skip layer it can see: the user-level hk config (`$HK_CONFIG_DIR/config.pkl`, else `$XDG_CONFIG_HOME/hk/config.pkl`, else `~/.config/hk/config.pkl`, evaluated with pkl) when it sets `skip_steps` covering a gated step, `skip_hooks` covering `pre-push`, `exclude`, or disables the `pre-push` hook; `HK_SKIP_STEPS`/`HK_SKIP_STEP`, `HK_SKIP_HOOK`/`HK_SKIP_HOOKS`, `HK=0`, `HK_FILE` and `HK_EXCLUDE` in the doctor's own environment (it cannot see another shell's environment, which dcg `custom.ship_protocol` covers for agents); `.hkrc.pkl` beside `hk.pkl`; and `git config hk.skip*` in any scope. The git probe fails closed: exit codes other than 0 (found) and 1 (none), a missing `git` or a timeout are errors, not "no skips". Add an exclusion only with a real reason (a fixer or lint that CI `hk check --all` already gates, or a step pre-push replaces, as `private-paths-outgoing` replaces `private-paths` which CI skips).
- **Case tables for every custom dcg pack:** each `unix/home/.config/dcg/packs/<pack>.yaml` has
  `tests/fixtures/dcg-cases/<pack>.tsv` (`deny|allow<TAB>command[<TAB>rule]`). The hk `dcg-packs` step replays
  them through the real `dcg` binary (`tasks/py/dcg_pack_cases.py`, hermetic HOME) and fails when a verdict differs,
  a pack has no table, a destructive rule blocks no deny row, or a pack with safe patterns has no allow row at all
  (dcg reports no rule for an allow, so each safe pattern's own allow rows are a review item, not checked). Add rows
  with every new rule; a row that dcg's built-in packs block first does not count for the custom rule.
- **Residual risk, by design:** the review report is a file the agent writes, so it is a deliberate speed bump that
  catches the rushed case, not proof that a separate reviewer ran (the owner chose this over a separate-process
  reviewer, 2026-11-28). dcg screens shell commands only: file edits (for example to `hk.pkl` or a git-ignored
  `mise.local.toml`) and branch creation through the GitHub API are outside it; review catches the first, and a PR
  from such a branch still shows no receipts.
- **doctor `ship-protocol`** fails if the pre-push step, the `pr:ship` marker or the dcg pack goes missing (host scope:
  also that `~/.config/dcg/packs/ship-protocol.yaml` is linked; run `mise dot apply && mise -C ~/.config/mise install --locked` after the merge that adds it or bumps `shipkit`).

## Preconditions kept by guards

| Precondition                                                                                                                                                                                                                                                                                                  | Guard                          |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| No global env var that turns off Claude Code feature-flag fetching (`DO_NOT_TRACK`, `DISABLE_TELEMETRY`, `CLAUDE_CODE_DISABLE_FEATURE_FLAGS`, `DISABLE_GROWTHBOOK`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `CLAUDE_CODE_DISABLE_SHIP`) in mise `[env]`, Dockerfile `ENV` or managed shell start-up files | `config-hygiene` doctor check  |
| Same for managed Claude settings (`env`, `skillOverrides`, `disableBundledSkills`) and, on the live host, `~/.claude/settings.json` and the current shell                                                                                                                                                     | `claude-ship-env` doctor check |
| No checkout `.venv` on PATH (`python.uv_venv_auto = false`; tasks use `uv run` or `.venv/bin/python`)                                                                                                                                                                                                         | `config-hygiene`               |
| Claude Code runtime state under `.claude/` (for example `scheduled_tasks.lock`) never fails a check; only `.claude/skills` and `.agents/skills` are forbidden at the repository root                                                                                                                          | `no-repo-skills`               |
| Repository auto-merge stays off                                                                                                                                                                                                                                                                               | `pr:ship` preflight            |
| A merged worktree is landed only after its learn review is recorded and nothing unshipped remains                                                                                                                                                                                                             | `pr:land`                      |

Scope telemetry opt-outs to the one command that needs them (for example `DO_NOT_TRACK=1 repowise init`), never globally.

## Known limits

- `gh event listen` is a preview feature; if it fails, `pr:ship` falls back to re-reading state every 60 s.
- Bots review only when a PR opens; their silence after a follow-up push is expected, not a failure.
- `gh run rerun` of a `pull_request_target` workflow replays the original workflow definition, not the fixed one on `main`.
  After fixing such a workflow, retrigger it by closing and reopening the PR (or pushing), so the run loads the current `main`.
- A crashed lead resumes by re-running `pr:ship`; it rebuilds its state from the PR.
