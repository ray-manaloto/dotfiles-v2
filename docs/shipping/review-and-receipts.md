# Review and receipts

Status: v2, adopted 2026-11-25 after an adversarial (EGM) review of v1.
Applies to every agent-authored change in this public repository.

## Decision

- **Option A**. An agent records `post-task-learn` before final review and tests, pushes a `wt/*` branch, opens the PR and waits
  for READY with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`. The lead merges through `pr:finish` (or the repository's
  equivalent). This holds for every task agent in every environment (D103). A mounted repository
  lease authenticates the merge request as the agents App (D167).
- **Claude Code `/ship` and `/steward` are retired for this repository.** Their unattended watch fetches, merges and pushes
  with `git -c core.hooksPath=/dev/null`, runs only "the project's own fast checks", and so lands code that never passed this
  repository's gates. They stay available for the owner's own ad-hoc use elsewhere.
- **Repository auto-merge is enabled after the 0.1.7 pin lands** (D140 amends that clause of D6). While shipkit
  0.1.6 is still pinned/installed on `main`, the flag stays `false` (`allow_auto_merge = false`): 0.1.6 refuses
  `pr:ship` while it is `true`. This change bumps the pin to 0.1.7 (`v0.1.7`, commit `1a9e6221`), whose repo-level
  preflight warns instead of refusing (it still refuses a PR that already carries a per-PR auto-merge request).
  Re-enabling is a post-merge step, after this pin bump is on `main` and `pr:land` has synced hosts to 0.1.7:
  `gh api -X PATCH repos/ray-manaloto/dotfiles-v2 -F allow_auto_merge=true`, then verify
  `gh api repos/ray-manaloto/dotfiles-v2 --jq .allow_auto_merge` prints `true` (re-apply once if an external
  flip-back is observed, and report it). Until that step runs, no PR can request auto-merge and `pr:ship` is
  unaffected.
  Enabling the repository capability does not by itself merge anything: a PR merges only when an auto-merge request
  exists on that PR and its required checks pass. Request auto-merge only after the receipts in [Steps](#steps), the
  Stage 1/2 gates and the bot sweep pass on the exact head — i.e. only at lead merge time, today
  through `pr:finish`'s sanctioned `--merge` call (which enqueues the PR on a queue branch) or as a lead/owner-terminal `--auto` request (see
  [PR finish](pr-finish.md#pr-finish); `pr:finish` does not request auto-merge, and managed Claude policy
  allows a Claude lead only the `--merge` form) — never at ship time. A task agent never requests it, and
  nobody requests it on a branch whose receipts are missing. `pr:land` remains mandatory after any auto-merge
  fires (learn review, plan close, main fast-forward, lock-step sync). The lead lands merged PRs while
  [automatic watcher landing](pr-finish.md#landing-merged-worktrees) is off pending #1270.
- **Verified protection truth (2026-12-08)**: classic branch protection returns 404 ("Branch not protected"); the
  single active ruleset `main: required CI` (id 28122634, `~DEFAULT_BRANCH`) enforces deletion blocking,
  `non_fast_forward`, and `required_status_checks` for `Lint, Gates, and Tests`, `Bootstrap Convergence` and
  `Image Build`, with `strict_required_status_checks_policy = false` (a stale branch need not be up to date) and a
  RepositoryRole bypass actor (actor_id 5, `always`; the current user can always bypass). So an auto-merge request
  can only fire once those three checks pass on the head.
- **Merge queue: enabled (2026-12-11).** Ruleset 28122634 carries a `merge_queue` rule (`MERGE`, `ALLGREEN`,
  `check_response_timeout_minutes: 60`, 5 entries to build/merge, min 1). A 2026-12-08 probe with a 5-minute
  timeout was rolled back because it left under 20 seconds of margin over the observed 4m42s `Lint, Gates, and
  Tests` run (PR #692). On a queue branch `gh pr merge N --merge --match-head-commit <sha>` enrolls the PR and must
  not carry `--author-email` (GitHub rejects a no-reply address on `enablePullRequestAutoMerge`, issue #812);
  `pr:finish` drops it there, waits for the real merge and keeps the flag on non-queue branches (see
  [PR finish](pr-finish.md#pr-finish) step 6). Rollback for any
  future ruleset change: re-`PUT` the captured JSON (`name`/`target`/`enforcement`/`conditions`/`rules`/
  `bypass_actors` only) to `/repos/ray-manaloto/dotfiles-v2/rulesets/28122634` and re-GET to verify.
- Hosted Claude Ship (Code Review, PR Steward) is out of scope: the docs restrict it to Team and Enterprise organizations.

## Roles

| Role                                                   | Does                                                                                             | Never                                                                    |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| Task agent (any environment)                           | edits, records the review, runs gates, ships with `pr:ship` and stops at READY | merge, force-push, delete branches                                       |
| Lead agent                                             | merges READY PRs with the sanctioned form through `pr:finish`                                    | force-push, delete branches, `--squash`, `--rebase`, `--admin`, an auto-merge request before receipts |
| Independent reviewer (fresh subagent)                  | reviews the exact diff read-only, reports verified findings                                      | edits files                                                              |
| Review bots (Greptile, Graphify, CodeRabbit, Repowise) | review once when the PR opens; Graphify also after a follow-up push                              | block a merge (advisory; quota-skipped is a pass)                        |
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

The remaining steps are in [PR finish](pr-finish.md#pr-finish).

1. **Worktree**: `mise run worktree:new <slug>`; commit on `wt/<slug>`.
   **Run `post-task-learn` after the first commit and before final review and tests** (D438). Check corrections, retries
   and plan errors. Apply small fixes in this PR, queue larger work for the daily run and retain the D146 owner exceptions.
   Record surviving proposals first. Record the review with the pinned plan ID, slug, plan digest, provenance and each
   `--proposal-id`. Use `no_new_proposals` only when none survive.

   Include exactly one checked line in the PR body. Replace the sample IDs with the recorded IDs.

   ```markdown
   - [x] post-task-learn rev-123 | prop-a applied here | prop-b queued | prop-c declined - already fixed in main
   ```

   With zero proposals use `- [x] post-task-learn rev-123 | no new proposals`. Keep private paths and proposal text out.
   Use the latest finished review ID and list each proposal once across all finished reviews of this checkout's plan
   since the PR's first commit. A later empty review leaves earlier proposals on the list.
   If a review recorded a survivor count without IDs, append a correction for that plan listing all
   the original IDs, including those missing from the count-only review. Keep the original record.
   Before starting the project gates, the sanctioned launcher checks for the review using its verified copy of the
   shipping helper. Local and remote gates also check the review when run separately.
   `pr:ship` checks the live body for the pushed head before promoting a draft or accepting an existing PR.
   Update the existing PR directly because `--body-file` only sets the body on creation.
   If final review or tests reveal a new lesson, make one short addendum with the original and new IDs, update the line
   and continue. No second learning pass. Give the lead each applied ID for `pr:finish --closes-proposal`.

2. **Gates on the exact head**, in order:
   On a `wt/*` branch in a repo with `.mode`, `pr:ship-gates` checks the plan, attestation and finished learning
   review before either the local or remote run. For a stack set `DOTFILES_PR_BASE` to the parent branch.
   1. Run `MISE_YES=1 mise run pr:ship-gates </dev/null` on the clean commit (no lane: the default remote legs use no
      Mac CPU; the explicit all-Mac form is `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates --local </dev/null`). This runs
      `hk check --all` (including the pytest modules of [the focused run](#which-tests-run-before-the-push)) and repo-scoped `mise doctor project`. It checks hk's effective plan for exclusions, its JUnit result for pytest
      and the clean commit before and after the run, then atomically stores the SHA in the worktree's Git directory.
      The hk pytest step and an unfiltered `py:test` run from the repository root share a per-worktree full-suite receipt
      for a clean commit. Targeted runs such as `mise run py:test tests/test_gate_slot.py` execute independently of the receipt, inside a shared gate:slot lane (never a bare `uv run pytest -n auto`).
      During shipping, shipkit captures the commit before invoking the local gates. Reuse of a matching combined
      receipt checks the current worktree, hk plan and effective file exclusions again. The plan must list
      pytest exactly once. Only file selection and false conditions can explain a skipped step.
      If the plan is empty or unreadable, inspect it with `hk check --all --plan --json` in the worktree. An ignored local hk
      override or a user configuration that disables required checks invalidates the receipt.
      Pre-push reuses pytest when every outgoing head matches the receipt. Other pushes run the ordinary pre-push
      pytest check in the current worktree. The separate review-receipts step checks each pushed stack commit.
      CI runs its own gates. New commits require fresh evidence except for a
      [proven merge of main](#receipt-reuse-after-a-main-merge).

      By default the heavy legs run in the dotfiles-v2 Linux container on the remote host (`DOTFILES_GATE_REMOTE_GUEST`,
      defaulted in `tasks/pr/ship-gates`), so they use no Mac CPU and hold no Mac gate lane: the exact committed HEAD (unpushed commits
      included) is bundled to a per-run scratch directory there, `hk check --all` runs with only `private-paths`
      excluded (it judges the machine it runs on) plus repo doctor, and the host-judging hk steps plus the `macos_host` pytest subset (`pytest -m macos_host`: tests
      that name the platform, marked automatically by `tests/conftest.py` or by hand, about a minute; skipped by
      mechanism on a non-macOS machine; the floor is the collected count) run on the Mac. The receipt
      is written in the Mac worktree only when every leg passed for that HEAD and the worktree is unchanged, and
      `pr:reship` accepts it unchanged. An unreachable host, a prep failure or a missing result fails the gate with the
      reason and keeps the scratch path; `mise run pr:ship-gates --local` runs everything on the Mac (in a lane) and
      is never selected silently (only `--local` needs the lane wrapper; the remote legs hold no
      lane; a machine that cannot reach the guest, such as the VM, exports `DOTFILES_GATE_LOCAL=1`, which selects the same all-local mode, so there too wrap it as `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null`). The scratch is removed on success; a failed cleanup after passing legs only warns. Inside a guest container or on CI the legs
      already are Linux and run in place.

   2. An independent read-only subagent review of `git diff origin/main...HEAD` (Claude uses the Agent tool; Antigravity
      (`agy`) uses its native read-only `invoke_subagent(TypeName="research")` subagent — never `agy -p`/`agy acp`
      per D18 and without falling back to `claude -p`; Codex uses the [agy reviewer pool](pr-finish.md#pr-finish);
      harnesses without a native subagent tool run `mise run review:stage1 --head <sha> [--round N]`, which runs the
      headless `claude -p` reviewer and fails unless its report holds the block below); fix every CRITICAL, HIGH and
      MEDIUM finding, then re-run 2.1. Every follow-up commit gets a new review round: no bot but Graphify re-reviews. Save the final report as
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
      **Verification altitude (`verification_altitude`, required).** The block carries a top-level
        `verification_altitude: {"result", "note"}` object, filled per the `verification-altitude` skill. `result` is one of
        `checks-only`, `project-code-tests`, `both`, `reduction-step` or `no-verification-change`; `note` names the check or
        test that verifies the change. `--print-template` emits `TODO` for both, and the guard refuses a `TODO`. A report with no
        `verification_altitude` is refused with a migration message pointing at `--print-template`.
        Verification budget (#844): a check of live or repo state is a `run =` shell line in `[doctor.checks.*]`, an hk builtin or a short shell task. New lines under `tests/`, `tasks/py/doctor_checks.py` or `tests/fixtures/doctor-canaries/` need a written justification that the change tests logic in our own code (a `Verification-Justification: <reason>` commit trailer; the `verification-budget` pre-push step fails on net growth without one). Proof for a state check is one red and one green run pasted in the PR body.
        Every harness runs the `verification-altitude-reviewer` definition (read-only) before recording Stage 1; the
        `verification_altitude.note` carries its verdict line (`verification-altitude-reviewer: ok` or `n findings`, each addressed).
        The `verification-altitude-reviewer` agent (Stage 1, read-only) is the owner of this item: its findings
        must be addressed or explained, a deletion outside a staged reduction series is refused, and the Tier A
        set of the project's reduction plan is never dropped.
      **Reuse (`reuse`, required).** One answer about new code and about mise. `{"result": "nothing-new"}` is the whole
        answer when the change adds or grows no script, wrapper, shim or hook and uses mise and the jdx tools as before.
        Otherwise `"result": "new-code"` with three short answers: `needed` (why it cannot go away, and why no doctor check,
        hk step, hk builtin or existing tool can do it), `shared` (the library functions that exist already, and where the
        shared part lives: shipkit, until its move the Python library) and `tools` (`documented`, or the link to the
        documentation and the reason). The reviewer compares the answer with the diff. Nobody has to approve it.
        A report without `reuse` is refused, except on a branch whose first commit is older than the item
        (`STAGE1_REUSE_SINCE` in the guard): there `--record` only prints a warning, so no open pull request stops.
        hk-config's pre-push step `script-reuse` (#1615) runs here and in each project whose `hk.pkl` picks it. It checks what can
        be counted against main: no new script of more than 25 code lines without a library file, no second copy of a
        library function, no block of six or more lines copied from another file. A good reason goes into a
        `Reuse-Justification: <reason>` commit trailer. Library files are those in a `lib` folder, so a new program in
        `tasks/py/` counts as a script. The trailer changes the commit, so run the check before Stage 1:
        `hk run pre-push --step script-reuse </dev/null`. In this repository `pr:ship`
        also runs it before the paid review.

   3. Record Stage 1 (`agy-code-review-guard.py --record --review-report .planning/<PLAN_ID>/reviews/<name>.md
--summary ...`) and Stage 2 (`--verify --run ... --proof ... [--red-run ...]`; the `--run` command must exit 0, and a
      failed `--verify` records nothing). The pre-push `review-receipts` step refuses the push otherwise (see [Enforcement](#enforcement)).
   - Run `--verify` in the worktree at the requested commit. The guard checks HEAD before each command and before
     recording the result. A trailing `||` must propagate failure, for example `|| false`, `|| exit 1` or `|| exit "$?"`.
     `|| echo false` is refused because echo prints the word and returns success.
   - **Stage 2 must be able to fail.** A receipt from a command that cannot exit non-zero proves nothing, so `--verify`
     classifies each `--run` before running it, in three tiers:
     1. *Refused* (obvious always-0 shapes, heuristic): a tail of `|| true` / `; exit 0` / `; true` / `&& true`; a
        pipeline ending in `tail|head|tee|cat|wc|sort|true` without `pipefail`; a bare `true`/`:`/`exit 0`/`echo`; `set
        +e` with no later `exit`; or `bash <script>` / `./<script>` whose source has no active `set -e`, no
        `exit <non-zero>` / `|| exit` / `return <non-zero>` and ends in `exit 0`/`true`/`:`/`echo`/`printf`.
     2. *Accepted as is*: a recognised verifier as the last `&&`/`;` segment (`pytest`, `python -m pytest`, `unittest`,
        `ruff`, `ty`, `shellcheck`, `hk check`, `mise doctor`, `cargo test`, `go test`, `test`, `grep`,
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

## Which tests run before the push

GitHub runs the full suite on the exact submitted commit, and nothing merges without that check. So the shipping gates
run only the tests that fit the change (#1179). `tasks/py/pytest_scope.py` picks them from Git, offline:

- every test module that changed, or that names a changed file by path, file name, Python module or mise task
  (`git grep -F -w` over the changed names between the merge base and the commit);
- always four modules that GitHub skips in part or runs differently: `test_pc_host`, `test_zsh_path_dedupe` and
  `test_agentsview_ops` (zsh and gio) and `test_offload` (container branch).

The gate prints the list. When no module names a changed file it says so and still runs the four; it never treats that
as "all tests" or as a pass without tests. hk's other steps and the repo doctor run as before.
A Mac also runs its `macos_host` tests, with `--local` and in the VM too, because GitHub tests only on Linux.

The gate prints the reason and runs the **full suite** instead when GitHub does not cover the commit: the target branch
or the commit has no `tasks/py/ci_test_proof.py` yet, the branch changes that file or `ci.yml`, CI can skip the tests of a
root Markdown change, the target is neither `main` nor `wt/*`, or Git cannot answer. `pr:ship-gates --full` (or
`DOTFILES_GATE_FULL=1` for a shipkit-launched `pr:ship`) asks for it.

A focused run writes its own receipts, `dotfiles-local-pytest-focused-v1` and `dotfiles-local-gates-focused-v1`, with the
commit, the merge base and a digest of the module list. They count only while all three still match, only for a push to a
`wt/*` branch, and never as a full receipt. For an upper layer run the gates with `DOTFILES_PR_BASE=wt/<parent>`, as
`pr:ship --base` does.

## Receipt reuse after a main merge

Fetch before shipping. Keep a mergeable PR at its reviewed head when main advances.
`BEHIND` alone calls for neither a merge nor another local run. The lead enqueues that
head with `pr:finish` once required checks and reviews pass. Queue CI tests the combined result.

If a conflict or required change forces a merge, leave all reports and receipts at their original
SHAs. Run the shipping gate command again to check which evidence still applies. For a main-targeting
`wt/*` branch, `pr_ship_receipts.py` walks consecutive first parents back to the evidence. Each hop
must have two parents, the second the unique merge base with `origin/main`. Git must reproduce
the merge tree cleanly. Compare the nonempty recursive raw diff from the parents' unique merge
base to parent one with the diff from parent two to the merge. Paths, modes and full old and new
object IDs must match byte for byte, including submodules. A clean merge of separate edits to the
same file can fail this test. A conflict resolution, intervening commit, changed diff or missing
proof requires fresh evidence. Stack pushes and upper layers still need the exact head.

| Evidence | What runs when the proof succeeds |
| --- | --- |
| Stage 1 | Check the original plan, report, tree and digest. Promotion and finish check the review route at the original SHA, including for documentation with no Stage 2. Never bypass a newer receipt or edit the report's head. |
| Stage 2 | Code pushes and reships require a passing run on the outgoing tree (D133). If the tree changed, repeat `--verify --run ... --proof ...` on the merged head. The guard keeps the latest merged proof alongside the original review and run. A new review clears both runs. |
| Pre-push review | Use the original tree and merge-base pair. Keep all findings, and a blocker that still stops. |
| Full pytest | Tests read scripts, hooks, schemas, tool settings, hk and Markdown runbooks. Rerun except for an unchanged tree or independent edits and additions to root `*.txt` and root lint settings (`.editorconfig`, `_typos.toml`, `rumdl.toml`, `ryl.toml`, `tombi.toml`). |
| Focused gates | No reuse. The merged commit has a new merge base; run the gates again on it. |
| Combined local gates | Recheck cleanliness, mutable hk inputs and the effective plan. Reuse for unchanged trees or independent edits and additions to root `*.txt`. Rerun hk and doctor for other changes. Local hk can use unaffected pytest evidence. A remote miss reruns all bundled legs because they issue one result. |
| Standalone Linux gate | Follow the task brief for Python and task changes. A local receipt does not stand in for the committed-head result from `gate:pc`. |
| Push, CI and enqueue | Always check the actual outgoing ref and run ordinary pre-push safeguards. Required checks and expected queue head stay bound to the actual PR SHA. CI never uses a local receipt. |

For either local receipt, only ordinary non-executable files can qualify for an exception.
Renames, deletions and type changes can break links from the other branch. The exceptions also
require unchanged gate definitions on the PR (`_same_inputs`). A new test or spelling rule can
make a file added on main fail even when both parents passed.

## One batched fix round per push

Each push draws findings from several reviewers, and every fix push re-runs the full gates (D159). After a push:

1. Wait for every reviewer that runs on that sha: the pre-push review, the bots and Stage 1.
2. Fix every critical or high (P0/P1) finding, and any medium the lead requires, in one commit.
3. Re-run the gates once and ship that commit.
4. List the remaining P2, medium, low and nit findings from the other reviewers in one follow-up issue (`gh:issue`
   once #1097 lands it, else `gh issue create --title ... --body ...`) instead of shipping again for them.

Stage 1 is unchanged: its critical, high and medium findings are still fixed or rejected before `--record`. D110's
two-round cap still holds: at the cap, stop and report to the lead.

## Pre-push review

`tasks/pr/ship` runs `tasks/py/prepush_review.py` (mise task `pr:review-prepush`) once before the push. It reviews the committed tree
against `--base`, else `.shipkit.toml` `[ship] base_branch`, else `main` (D230, D237).

The managed Git hook `review-pre-push` checks each outgoing branch at `github.com/ray-manaloto/*`,
including new projects. It runs independently of hk, `HK=0`, shipkit and the choice of wrapper.
It ignores other destinations, tag updates and deletions. It uses the plain-documentation exemption
below only against `origin/main`, and only when both the outgoing diff
and every commit since `origin/main` touch ordinary, non-executable documentation files.
A stacked layer pushed without `pr:ship` is therefore checked with its parents against `main`. A layer that only reverses its parent leaves nothing
to review there, so it ships with `pr:ship --base wt/<parent>`.
The hook asks the destination for the base branch (`git ls-remote`, as the leak scan does) and refuses until `git fetch origin` when
`origin/<base>` differs from it or the destination cannot be read: a stale or locally moved tracking ref must not shrink the reviewed diff.
It also refuses when the destination has no such branch. If the repository is empty, create a first commit on its `main` on GitHub,
run `git fetch origin`, and rebase the branch onto `origin/main`. If the base branch has another name, set `[ship] base_branch` in
`.shipkit.toml` and commit it. If the base of a `pr:ship --base` no longer exists there, rebase the branch and ship it against the current base.
Symlinks, gitlinks and `.txt` files need review. Programs can read text files as build inputs or dependencies.
The hook recognizes the managed GitHub host names and requires origin to name the destination project.
It uses the target selected by `pr:ship`. Without that selection it reads `.shipkit.toml` from
each outgoing commit, so an edit in the current worktree cannot change the base for another branch.
On refusal, commit any pending changes and run this in the outgoing branch's worktree, including in a project container.

```sh
mise -C "$(git -C "$HOME/.config/mise" rev-parse --show-toplevel)" run pr:review-prepush --repo "$PWD"
```

For a stack layer, specify the same `--base` as for `pr:ship`. Before reporting READY, answer each P1
on the PR with `fixed` and the commit or a reason it does not apply. Include every finding and answer in READY.

- **Who reviews:** the step reads `env:quota` once and picks one AI with allowance left. An AI that did not write the change goes first
  (from the `Co-Authored-By` lines of its commits); the author's own AI goes last, in a new session. An AI whose reading says `no` is
  skipped, and one whose reading is `unknown` comes after every `yes`. When no commit names an AI, nobody is put last and the PR says so.
- **Risky files** (`RISKY_FILES` in `tasks/py/mise_upgrade_policy.py`) get a second review attempt even when both readings are unknown.
  A measured balance below the review minimum can cover only the first proven review. The receipt and PR explain any missing review.
- **Codex:** `codex -p prepush -s read-only exec review --json --effort medium --base <sha>`, 10 minutes. Its P0 does
  not stop the push yet: the PR lists it as serious, until the comparison on old PRs has gone well (`ADVICE_ONLY`, #1449). The profile
  `~/.codex/prepush.config.toml` sets the effort, ties P0 to the blocker section of `REVIEW.md` and hides the installed skills. Codex
  ignores a missing profile without a word, so the step first asks Codex, without a model call, what it would tell the model. When the
  profile does not apply, Codex does not review and the PR says why. The doctor check `codex-prepush-profile` runs the same test.
- **Claude:** the built-in `/code-review` through its `/review` alias (a user skill can replace the name, not the alias), with
  `CLAUDE_LEVEL` and `CLAUDE_MODEL`, 15 minutes. It gets reading commands only: other commands are refused, and no MCP server
  and no user settings are loaded, and Claude does not review a repository that has a `.claude/settings.json` (#1274). When present, it follows the repo-root `REVIEW.md` of the base, never the branch's own copy. Without that file Claude uses its built-in review and Codex's prepush profile uses the ordinary P0 definition. An Important finding that
  starts with `BLOCKER:` is a blocker. Severities are shown as priorities: blocker P0, Important P1, Pre-existing P2, Nit P3.
- **A review counts only when it is proven:** the program ended well, its result has the expected form, and its own log holds the patch
  header of a changed file (for Claude, `REVIEW.md` too when present). A review that is cut off, runs out of time or shows no proof does not count, none of its findings
  are kept, and the next AI starts. Each AI is tried once per run.
- **Exhausted allowance (D3)** requires an exact `not_reviewed` receipt that records exhaustion for both reviewers.
  The hook checks `env:quota` again. Both readings must be successful, fresh and say no. A timeout, failed reviewer,
  unknown quota or unreadable receipt cannot establish exhaustion. The PR must say "Not reviewed" and why.
- **Only a blocker stops the push, once** (exit 3); for now only one from Claude. Fix and commit, or run the same `pr:ship` with `--blocker-answer '<why it is wrong>'`.
  The review of a fix does not stop the push again. After an answer only a new blocker stops, once too: one with another file or title
  than the answered ones, so the same blocker in other words needs an answer again. A blank answer is none. Uncommitted changes to tracked files also exit 3.
  All detached worktrees share one receipt, so on a detached HEAD every unanswered blocker stops, also one in the review of a fix. An answer
  there counts only for commits that contain the answered one.
- **When the step breaks** the wrapper still checks for an unanswered blocker (`prepush_review.py --open-blocker`).
  The managed hook still requires proof. It refuses on unreadable evidence and times out after 30 seconds.
- **The PR says it:** one comment per commit, updated by later runs, with who reviewed, which AIs did not and why, the blocker with its
  answer, and every other finding. A finding that the leak scan flags is listed without its text. If it cannot be written, `pr:ship` fails after the push: run the same command again.
- **Receipt:** `<git-common-dir>/prepush-review/<branch hash>.json`, keyed to tree and merge base, so a message-only commit or a clean merge of
  main reuses the review unless `REVIEW.md` on the base changed. Then rerun the review. If both reviewers have exhausted
  their allowance, the PR still lists earlier findings and explains the exception. `findings` holds only a blocker that still stops,
  and the hk `review-receipts` step refuses the push while one is
  there. Everything else is in `open_findings`. `DOTFILES_PREPUSH_REVIEW=1` requests the additional hk receipt check in
  dotfiles-v2. The managed hook checks the current receipt format on every covered push. Rerun the review for an older or damaged receipt.
- **REVIEW.md:** the repo-root `REVIEW.md` holds our recurring defect classes with concrete triggers, and it defines what
  Important means here. A rule earns its place by a `/eval-builder` run (`claude code-review eval`) on the committed set in
  `.claude/code-review/eval/`. Tune on the tuning cases, judge by the held-out test totals, and keep a rule only when
  `show --compare` says it helped. Runs bill to the subscription (D8), so each run needs the owner's yes.
  The first comparison (2026-12-20, two runs without the file and one with it) showed no gain beyond chance, so the current
  rules are unproven. Keep the rules inline: `/code-review` skips an `@` include of a file in another folder without saying
  so, and the `review-md-eval` doctor check fails on any `@` line.

### Leaving one AI out of the review (`--without`)

`~/.local/bin/dotfiles-sanctioned pr:ship --without codex "<reason>"` doesn't ask that AI and sends it nothing of the change (#1935).
`pr:reship` and `pr:review-prepush` have the same option.

- **Allowed for one case only:** the provider's content check stopped that AI's work on this change, and another AI finished it. It isn't
  a way around a strict reviewer, a slow one or an empty allowance; the step already skips an AI without allowance.
- **Only `codex`:** `--without claude` is refused, because Codex findings are advice (D259) and nobody could stop the push then. The lead decides.
- **Give it each time:** in every `pr:ship`, `pr:reship` and `pr:review-prepush` of the change, also after a new commit and from another
  container or clone. Nothing remembers it, and a run without it asks the AI again.
- **It's public:** the name and the reason are in the receipt and in the PR comment ("did not review: left out (...)"). Use general words,
  without a private project or what was stopped. Secrets, home folders and tailnet names are masked as in other answers.
- **Another AI must review.** When `--without` starts a new review, the change needs its full number of reviews from the other AIs: one, or two for risky files.
  If they can't give them, or their review fails, it stops (exit 3) before the upload, names the risky files, and the lead decides.
  Without the option, a missing second review is only named in the PR, as before.
- **Refused as well:** an unknown name, a missing or empty reason, and `--without` together with `--no-ai`.
- **An earlier review stays valid,** also one by the AI that is now left out: the same tree isn't reviewed again, its findings stay in the PR
  and its blocker still needs an answer. That holds for a risky change with only one earlier review too, as without the option.
  The PR then shows that review, not the option.

### Shipping without any AI (`--no-ai`)

`~/.local/bin/dotfiles-sanctioned pr:ship --no-ai "<reason>"`, typed by the owner in their own terminal, starts no reviewer and needs no Stage 1/2 receipt. Tests, leak scans,
the other pre-push steps and required CI still run. It records the reason, commit and time in `<git-common-dir>/prepush-review/no-ai-<sha>.json`
and posts "Not reviewed" with the reason as a PR comment, so the reason is public. The record covers that one commit: a new commit needs the
flag again, and a normal `pr:ship` of the same commit removes it. Then run `~/.local/bin/dotfiles-sanctioned pr:finish --pr N --sha <sha>`. The worktree still comes from `worktree:new`, which pins the PLAN_ID.
The owner's direct push requires the explicit `DOTFILES_OWNER_PUSH=1` marker. The sanctioned command sets that marker
and must also supply the record above. The dcg rule `ship-marker-forgery` rejects agent commands that set the marker.
Git refuses the marker when a known agent is in the process ancestry or the ancestry is unreadable. This check cannot
identify a renamed harness or an unrelated process running as the same user. It checks the six managed
harnesses through PID 1, including Hermes and the OpenCode service. When a container hides the caller's
parent, the marker alone is insufficient. The sanctioned command must also supply the commit waiver,
and the hook checks the container's PID 1.

The hook logs both exceptions locally with time, project, commit and reason. Count accepted branch updates with
`cut -f4 ~/.local/state/dotfiles-v2/review-exceptions.tsv | sort | uniq -c`. Delivery can still fail later.
`pr:ship` posts the reason. When using another tool, put the reason on the PR once it exists.

## Enforcement

Until 2026-11-28 these steps were voluntary in Claude and Codex: the receipt guard ran only as an agy hook, and nothing
stopped a bare `git push`; PRs #180–#187 skipped `pr:ship` and the subagent review.

- **Managed Git hook** `review-pre-push` checks the outgoing commit as described above. The doctor check
  `git-hooks-effective` checks its registration and command. Remote APIs, website edits, GitHub bots, custom SSH host aliases and clients
  that do not run managed Git hooks are outside its reach. For an emergency rollback the lead can replace only
  the `command` line under `[hook "review-pre-push"]` in `unix/home/.config/mise/conf.d/dotfiles.toml` with
  `command = true` and roll out that change through the usual sync. Restore the original line and sync after repair.
- **hk pre-push `review-receipts`** (`agy-code-review-guard.py --check-push`) reads git's pushed refs. For each
  `refs/heads/wt/*` head it accepts `pr:ship` (`DOTFILES_PR_SHIP=1`, set on its own push) and the managed
  `gh stack push` / `gh stack submit` commands. Stack updates must create or fast-forward matching `wt/*` refs.
  Every head in a stack push and every upper layer shipped with `pr:ship --base` requires a Stage 1 receipt for that
  exact SHA carrying an unchanged `--review-report` that names it, and a passing Stage 2 receipt with at least one
  `--run` command. A layer can undo a parent's code change and appear empty against main.
  For ordinary main-targeting pushes, the guard exempts a branch whose
  changed paths (against `merge-base origin/main`, renames listed on both sides) are all plain docs (`.md`, `.mdx`, `.markdown`,
  `.rst`, `.adoc`). Agent instructions always need review. This covers `AGENTS.md`, `AGENTS.override.md`, `CLAUDE.md`, `CLAUDE.local.md`, `CODEX.md`, `GEMINI.md`, `REVIEW.md`, `SOUL.md`, `SKILL.md`, `copilot-instructions.md`, `*.instructions.md`, `*.prompt.md`, anything under `.agents/`, `.claude/`, `.codex/`, `.cursor/`, `.gemini/`, `.github/`, `.hermes/`, `.opencode/` or `.zcode/` at any depth, and anything in a `skills/<name>/` folder. Paths are matched relative to the repo root. The owner's own push is exempt with `DOTFILES_OWNER_PUSH=1 git push ...`. With no merge base the push is reviewed.
- **dcg `custom.ship_protocol`** (`unix/home/.config/dcg/packs/ship-protocol.yaml`) stops agents in every harness from
  skipping push hooks (`--no-verify` and its abbreviations, `HK=0`/`HK_SKIP_*`, `-c`/`--config-env` for
  `core.hooksPath` or `hook.*` on a push, `GIT_CONFIG_COUNT/KEY_n/VALUE_n/PARAMETERS`, any non-read
  `git config` of `core.hooksPath` or `hook.*`, a push with git pointed at another config through
  `GIT_CONFIG_GLOBAL/SYSTEM/NOSYSTEM`, `HOME` or `XDG_CONFIG_HOME`, and `push --no-verify` aliases) and from setting
  either marker by hand. The pre-push hooks are `hook.*` entries in `~/.gitconfig`. dcg screens the agent's own command line, so `~/.local/bin/dotfiles-sanctioned pr:ship` still pushes, and the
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
| Repository auto-merge capability is enabled after the 0.1.7 pin lands (flag stays `false` until the post-merge re-enable step), and a per-PR request exists only after receipts on the exact head (lead/owner-terminal only; `pr:finish` merges immediately and never requests it) | `pr:ship` preflight (shipkit 0.1.7 warns on the repo-level setting, refuses a per-PR request at ship time) |
| A merged worktree is landed only after its learn review is recorded and nothing unshipped remains                                                                                                                                                                                                             | `pr:land`                      |

Scope telemetry opt-outs to the one command that needs them (for example `DO_NOT_TRACK=1 repowise init`), never globally.
