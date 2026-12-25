---
name: task-agent-brief
description: >-
  The contract for a task agent that implements one change in a dotfiles-v2
  worktree and ships it to a READY pull request. Use when a lead or owner says
  "load task-agent-brief", hands over a worktree slug and PLAN_ID, or when
  starting any non-documentation change that must pass Stage 1 review, Stage 2
  verification, hk and doctor gates, and pr:ship.
metadata:
  upstream-kind: original
---

# Task agent brief

Work through the steps in order. Each ends on a completion criterion. The guard,
schema and protocol doc own the report format; this skill owns the order of work.

## 1. Stay in the worktree

Work only inside the worktree you were given. The main checkout is shared with other agents.

- Run git as `git -C <worktree> ...` or `cd <worktree> && ...`; keep scratch under `~/dev/tmp/<slug>/`.
- Never run `git checkout`, `git switch` or `git reset`, and never edit a file, in the shared main
  checkout (the repo root your lead names; your worktree is a sibling of it).

Done when `git -C <worktree> branch --show-current` prints your `wt/*` branch.

## 2. Plan files

Keep `.planning/<PLAN_ID>/` current as you work: `task_plan.md` with `### Phase`
headings and an `## Errors Encountered` table. Record every error
and its resolution in the table when it happens.

Done when each phase's status matches the work done and the Errors table lists each error you hit.

## 3. Stage 1 review loop

Review is independent and read-only. Dispatch by harness:

- **Claude:** spawn one reviewer with the Agent tool (`subagent_type: general-purpose`); never use a
  branch-target `code-review` Skill (it detaches the shared checkout).
- **Antigravity (`agy`):** spawn a read-only `research` subagent via `invoke_subagent(TypeName="research")`
  inspecting the exact-head diff against `~/.agents/review-standards.md` and returning the `json stage1-findings`
  block (D18: never use `agy -p`/`agy acp`, and never fall back to `claude -p` / `mise run review:stage1`).
- **Codex:** submit every pre-push review to the two-tab agy pool (three parallel requests per tab) per
  `docs/pr-shipping-protocol.md`; use `review:stage1` only after the shepherd confirms >30 min unclaimed
  (record timeout in `--summary`) or follow the documented quota reroute (Codex when agy depleted, agy when
  Codex depleted, Claude when both depleted) with exact-head reroute metadata before promoting the draft.
- **Harnesses without a subagent tool:** run `mise run review:stage1` when available, else ask the lead.

Every reviewer brief must carry:

- worktree path, goal, and `git -C <worktree> diff <base-ref>...HEAD` (`origin/main` for main-targeting PRs;
  for an upper layer, fetch `refs/heads/wt/<parent>:refs/remotes/origin/wt/<parent>` and use `refs/remotes/origin/wt/<parent>`);
- a ban on checkout, switch, edits, commits, pushes, and any `cd` into the main checkout;
- a request to probe behaviour safely, apply `~/.agents/review-standards.md`, and emit findings JSON
  (`critical`, `high`, `medium`, `low`, `nit`).

Required in every harness: run the `verification-altitude-reviewer` read-only on the diff, using
the repo path ending `opencode/agents/verification-altitude-reviewer.md` as its instructions (OpenCode runs the agent
natively on a free model; Claude, Codex and agy run a read-only subagent with that file; no per-harness copies).
Record its verdict in `verification_altitude.note` (`verification-altitude-reviewer: ok` or `n findings`, each addressed).
**Verification budget (#844).** A check of live or repo state is a `run =` shell line in `[doctor.checks.*]`, an hk builtin or a short shell task. New lines under `tests/`, `tasks/py/doctor_checks.py` or `tests/fixtures/doctor-canaries/` need a written justification that the change tests logic in our own code (a `Verification-Justification: <reason>` commit trailer; the `verification-budget` pre-push step fails on net growth without one). Put that line in the last paragraph of the commit message, directly next to `Co-Authored-By:` with no blank line between them: git parses trailers only from the final paragraph, so a line in an earlier paragraph is ignored and the step fails (the failure now names such a line). Proof for a state check is one red and one green run pasted in the PR body.

Batch review fixes into one push. Loop: commit, review that exact sha, fix every critical, high, and medium
finding, commit fixes, and review again (fan out diffs >~1,000 lines across read-only reviewers per the global
"Large reviews fan out" rule). Done when a round reports zero open critical, high, or medium.

**Temporary SubQ Savant 1.4 Free (`[max]`) dual-pass (`D141`):** While `opencode/subq-savant-1.4-free`
appears in `opencode models`, load `opencode-savant-review` to run via the ephemeral `savant`
subagent (1) `@egm-adversarial-review` on the PR execution plan before coding (skip if already
EGM-reviewed), and (2) automated plain-prompt code review (reserving bare `/review` for
human-supervised interactive sessions) on the committed diff — launched detached in parallel with
independent Stage 1 and step 4 local gates, never after READY, before
`~/.local/bin/dotfiles-sanctioned --slot pr:ship`. Fix confirmed critical/high findings before
merge; mediums are lead judgment (fix now or follow-up issue); low/nit get a follow-up issue
only. Advisory only like free GHA bots (`D3`/`D24`) — never alters Section 3's Stage 1 `Done`
criterion or `D110`'s 2-round cap, never feeds Stage 1/2 machine receipts, and fails open on
retirement, HTTP 429, or 15m timeout (recorded in `stage1.md` prose). The ship push waits for
the Pass 2 verdict or the timeout-logged skip, never past the 900s budget.

## 4. Gates and commits

- Start on the clean commit under review. Check `git rev-parse --verify HEAD` against that SHA and run
  `MISE_YES=1 mise run pr:verification-budget </dev/null` before waiting for a lane. Stop on failure.
  If HEAD changes before or during the gates, restart on the new commit, including the trailer check.
  The pre-push hook checks the verification budget again.
- Run the local shipping gates, and `pr:ship`/`pr:finish` (via `--slot` on the launcher, never an env prefix, which prompts), while holding a shared slot:
  `mise run gate:slot -- <cmd>`. Never write your own slot wrapper or touch a lane file by hand (the kernel holds the
  lane; nothing is reaped); `mise run gate:slot --status` shows the kernel's view and the pressure signals (admission is by free lane and pressure, never load average; a waiter prints why it waits and gives up after 30 minutes with exit 75, so report that to the lead rather than retrying blindly; a lead `--grant` waives CPU pressure once for a matching label within 15 minutes, with the use logged and lane and memory limits enforced), and the Shared gate slots section of
  `docs/shipping/gate-slots.md` has the protocol. The first gate creates a private slot directory on each host or guest.
- Run `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` on that same SHA. By default
  the Linux container on pc runs `hk check --all` (including full pytest) and repo-scoped `mise doctor project`.
  The remote gate requires a passing pytest step and the full-suite receipt for that SHA. This covers
  Python and task changes in one run. See `docs/shipping/review-and-receipts.md` for the host checks
  and explicit local mode.
  The shipping callback and pre-push check the current hk configuration before reusing the receipt for that clean commit. Targeted `py:test` commands
  run independently of the receipt but still take a gate:slot lane themselves (DOTFILES_GATE_NO_AUTO_SLOT=1 opts out; never call bare `uv run pytest`). CI runs its own checks.
- Run shipping directly as `~/.local/bin/dotfiles-sanctioned --slot pr:ship [flags]` (runs the pinned `main` copy of the task, not
  your worktree's; plain `mise run` forms of the sanctioned tasks prompt the owner). The lane covers local work and pre-push
  hooks. A successful push frees it before the remote CI wait.
- Stage files by name. Write a multi-line message to a file with the Write tool and commit with `git commit -F <file>`.
- End the message with the attribution line your harness supplies, unless the owner's own rules say otherwise (D205).
  The same goes for the PR-body footer (step 8). Add none when the harness supplies none.

Start each long command once with the background option and wait for its completion notification; never add `sleep N` shells or `pgrep -f` loops to wait for it (dcg refuses them, section 6).

Done when local shipping gates exit 0 and the tree is clean. Run them before recording review receipts.
For subsequent edits return to step 3. Step 7 covers a necessary merge of main.

## 5. Record Stage 1 and Stage 2

- Write `.planning/<PLAN_ID>/reviews/stage1.md`. Generate the skeleton with
  `python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --print-template --head <committed sha> --review-report <path>`
  and fill it. The template, `schemas/stage1_findings.schema.json` and the Stage 1
  section of `docs/shipping/review-and-receipts.md` define every field; read those, not memory. The `research` array must list
  all eight routes (`local`, `history`, `openwiki`, `ctx7`, `exa`, `firecrawl`, `last30days`, `github`); the template emits them with `TODO`. Fill `verification_altitude` per the `verification-altitude` skill.
- `head` is the exact committed sha under review, so commit before each round.
- For any degraded last30days source, run `last30days-browser-fallback`. Mark the source
  error in the last30days note and add a `browser-<tool>` entry with visits and outcomes.
- Record Stage 1: `... agy-code-review-guard.py --record --review-report <stage1.md> --summary "..."`.
- Record Stage 2: `... --verify --run "<command that drives the changed behaviour, absolute paths>" --proof "<what you observed>"`.
  The guard executes `--run`. It must be able to fail (exit non-zero when a verdict
  is wrong); the protocol doc's Stage 2 section says which shapes it refuses and when `--red-run` is needed.

Done when both `--record` and `--verify` print `ok: true` with a `commit_sha` equal to the current HEAD.

## 6. dcg-safe habits

Probe a command first: write it to a file with the Write tool, then run
`dcg test --stdin --explain < <abs file>` (the command stays data, no quote escaping). The output has the rule ID
and dcg's own "Safer alternatives". Common blocks, by rule:

| Blocked shape | Rule | Safe form |
|---|---|---|
| `PY=$(command -v python3); "$PY" -c ...`, `"$(mise which x)" ...`, `$(cmd) -c ...` | `heredoc.posix:inline-launcher-unverified`, `heredoc.shell:launcher-unverified` | Spell the executable literally (`python3 -c ...`, a `python3 -c` loop is fine) or paste a path resolved in an earlier call; else a Write-tool script, `bash <file>` |
| `curl \| bash`, `bash <(curl ...)`, `cat <<EOF \| bash`, `xargs sh -c "$CMD"`, `sed -f /dev/stdin`, escaped-quote pipe into `python -c` | `heredoc.posix:pipeline-consumer`, `heredoc.posix:process-substitution`, `heredoc.posix:inline-launcher-unverified`, `core.filesystem:sed-exec-unverified` | Write the body to a file with the Write tool, run `bash <file>`; fetch to a file, then `sed -n 60,100p <file>` (plain `grep \| sed -n` is allowed) |
| `> f` onto an existing file, a dynamic (`> $X/f`) or not-yet-created-directory path; `git show r:p > p` | `core.filesystem:redirect-truncate-root-home`, `core.filesystem:redirect-truncate-dynamic-path`, `core.git:show-redirect-overwrite-source` | A new literal absolute path with an existing parent (per-round names: `diff_r2.patch`), `>>`, `producer \| dcg create-new <abs path>`, or the Write tool; `mkdir` in an earlier call; `git show r:p > p.from-ref` |
| `mv "$SRC" ...`, `mv` of a home source out to `/tmp` or elsewhere, `mv /etc/x` or `/opt/x` into the Trash | `core.filesystem:mv-dynamic-path`, `core.filesystem:mv-sensitive-source-root-home` | Literal paths; soft-delete with `mv <literal home path> ~/.Trash/<name>` or `mv f f.deleted-YYYYMMDD` (not for a file directly in `~`); on `pc` use `mise run pc:trash '<path>'` |
| `rm -rf <path>` | `core.filesystem:rm-rf-general`, `core.filesystem:rm-rf-root-home` | The Trash move above; `rm -rf` is allowed only on a literal path under `~/dev/tmp/` (not the directory itself, no `..`, `*` or `$VAR`; dcg cannot see a symlink inside scratch) or in a literal `/tmp/<subdir>`; otherwise ask the owner |
| `eval "$X"`, `ssh pc eval "$X"`, `ssh pc "$CMD"` (a literal `ssh pc eval ls` passes) | `heredoc.posix:eval-dynamic`, `heredoc.posix:inline-launcher-unverified` | No `eval`: send a literal command (`ssh pc "uname -a"`) or `ssh pc bash -s < <abs script>` |
| `sleep 300` alone (any segment of 120 s or more), `while pgrep -f x; do sleep 20; done` | `custom.background_waiter:sleep-only-waiter`, `:pgrep-self-matching-waiter` | Start the long command once with the background option and wait for its completion notification; GitHub: `gh event listen ... --timeout` or `mise run gh:watch-run --run-id <run-id> --interval 60`; a process you did not start: one bounded `while kill -0 <pid>` loop. Also refused: a 120 s+ sleep inside real work and a bounded `pgrep -f` loop; put the long back-off in a script file |
| `HOME=/tmp/x <cmd>`, a "throwaway HOME" probe | `custom.probe_hermetic:home-override-without-env-i` | `mise run probe:hermetic -- <cmd>` (env -i; HOME, XDG, harness and mise state in scratch; exit 70 if live state changed) |
| `pkill -f x`, `git branch -d/-D`, `git checkout -- .` | `custom.mise_protect:broad-process-kill`, `core.git:branch-*`, `core.git:checkout-discard` | `kill <pid>` found with `pgrep`; `git branch -vv` then owner approval; for `git checkout -- .` ask the owner (`git stash` can be blocked by hooks) |

- After a block, use the safe form or report it to the lead; rewording the same command is off the table.
- A heredoc-script-hint hook names the redirect, process-substitution and launcher shapes before dcg blocks them.
- Push only through `pr:ship`.
- In a throwaway clone, global `hook.*` gitconfig still runs hk; set `HK=0`, `HK_SKIP_STEPS` or `hook.<name>.enabled=false`.

## 7. Fetch before shipping and keep a mergeable head

Run `git -C <worktree> fetch origin`. Never merge main just because it moved. A mergeable branch
can ship and enter the queue while behind. The queue tests it with current main.

Only merge `origin/main` to resolve a conflict or take a required change. Never rebase. Run the
step 4 shipping gate command so it can check the original receipts. Leave each report at its reviewed
SHA. A proven main-only merge with a byte-identical PR diff can reuse evidence as described in
the "Receipt reuse after a main merge" section of `docs/shipping/review-and-receipts.md`.
When the merged tree changes, repeat Stage 2 `--verify` on that tree (D133). It uses the original
Stage 1 report and records the new proof separately.
For a changed diff or an unproven merge, repeat steps 3–5. Stack layers require exact-head evidence.

Done when the clean branch is ready to ship with valid evidence. Main ancestry is not a prerequisite.

## 8. Ship, record the review at READY, then stop

`~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "<conventional title>" --body-file <file> </dev/null` (`--title` and `--body-file` apply when the branch has no PR yet).
For an upper layer, add `--base wt/<parent>` using the parent branch from Stage 1.
End the PR body with the footer your harness supplies (step 4).
After each push run one batched fix round (`docs/shipping/review-and-receipts.md`): wait for every
reviewer on that sha (the pre-push review, the OpenAI advisory review, bots, Stage 1); fix every critical/high
(P0/P1) and any medium the lead requires in one commit (back through steps 3 to 5, gates once); list the
other reviewers' remaining P2/medium/low/nit findings in one follow-up issue instead of reshipping (Stage 1
mediums are still fixed or rejected, as step 3 says). D110's two-round cap holds;
at the cap, or after three pushes for one cause, stop and report to the lead.

Before the push, `pr:ship` has one AI with allowance left review the change (Codex or Claude `/code-review`; two for risky files).
Only a blocker stops the push, once (exit 3): fix it, commit, and go back through steps 3 to 5, or, when it is wrong, run the same command
with `--blocker-answer '<why>'`. That text is public. Every other finding is in the PR comment. Fix one you confirm at its `path:line` in
the same batched fix round; never reship for such a finding alone. List each one in the READY report, a Codex P1 first, with your
answer. If nobody reviewed, the PR says so and why; say it in the READY report too.
A clean tree is not reviewed again at ship time. See "Pre-push review" in `docs/shipping/review-and-receipts.md`.

When `pr:ship` prints READY, run the `post-task-learn` skill in the task worktree. Inspect the plan errors, retries and review findings.
Record proposals that survive and run `mise run learn:record-review` with the pinned `--plan-id`, `--worktree-slug`, plan path,
digest and provenance. Use `no_new_proposals` only after a real review with zero survivors. Verify the ledger row has the
pinned plan ID, a finished outcome and a timestamp at or after the PR's first commit. Report it with the READY sha, then
stop. If recording fails, report the blocker and preserve the worktree.
Automatic watcher landing is off pending #1270. The lead or owner merges and finishes with
`~/.local/bin/dotfiles-sanctioned --slot pr:finish --pr N --sha <READY sha> ...` (see step 6, "`pr:finish` reference", in `docs/shipping/pr-finish.md`).

After a land, `pr:land` starts the D20 lock-step sync of `main` to every target in the background (CI-gated, receipt under
`~/.local/state/dotfiles-v2/lockstep/`, read with `mise run sync:all --status`; pause pc with `mise run sync:hold --on`). Do not run
the manual sync steps yourself; see "Lock-step sync" in `docs/shipping/lockstep-sync.md`.

## 9. Hard limits

Keep out of committed files: secrets, private hostnames, `/Users` paths. Never print
env vars or secrets, use `set -x`, mutate mise install dirs (set `MISE_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0` in probes), bypass hooks with
`--no-verify`, or weaken a safety setting. Commit only; propose live machine or settings changes to the lead.

## Reporting to a Claude tab

Never type into a Claude Code tab with `hc send` or `agent-send`: a focused
background-subagent view swallows the text instead of the main thread, and
`agent-send` refuses with exit 66. Report by pointer file. Write the report to a
file, run `agent-send <lead-tab> --file <path>` (it defers the file to
`agent-inbox` and prints `DELIVERY-DEFERRED`), and the shepherd relays it to the
lead with `SendMessage`. A Claude sender uses `SendMessage` directly.

## 10. Report

End with a concise report holding:

- `Research checked:` listing all eight canonical routes with `used` / `no-hit` / `failed` / `not-applicable`
  (the same list as the `research` array in the Stage 1 report; definitions in `docs/shipping/review-and-receipts.md`,
  skeleton from `agy-code-review-guard.py --print-template`): `local` (`git grep`, `rg --hidden`), `history`
  (`agentsview-finding-history` skill), `openwiki` (`openwiki_search` MCP), `ctx7` (`find-docs` skill),
  `exa` (`exa-search` skill), `firecrawl` (`firecrawl` skill), `last30days` (the `last30days:last30days`
  skill, not a PATH binary) and `github` (`gh`). Name each failed route and its error;
- root cause or design;
- red-to-green evidence: commands and their output;
- commit sha, PR number and the READY line;
- review rounds, with each round's open count;
- gaps left;
- the recorded `post-task-learn` outcome and any proposals or recording blocker.

Done when each bullet is present; a missing bullet is a defect in the report.
