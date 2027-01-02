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

Check the issue and `PLAN_ID` pin with `mise run pwf:status --here` before editing a handed-over worktree.
`mise run worktree:new <slug> --issue <N>` sets up a new one. For a missing plan in an existing worktree,
initialize and attest it, pin its ID and issue in `mise.local.toml` and run `MISE_YES=1 mise deps`.

Before the first edit of tooling, fill `## Existing solutions` in `task_plan.md` and send the lead the same text
(dotfiles-v2 `docs/shipping/existing-solutions.md` has both forms). The edit guard and the commit refuse without it.

Keep `.planning/<PLAN_ID>/` current as you work: `task_plan.md` with `### Phase`
headings and an `## Errors Encountered` table. Record every error
and its resolution in the table when it happens.

After the first commit and before final review and tests, run `post-task-learn` (D438). Apply small fixes here.
Queue larger changes for the daily run. Record each surviving proposal first, then the review with its IDs,
the pinned plan ID, slug, plan path, digest and provenance. Verify a finished outcome and a timestamp at or
after the first commit. A new lesson from the final review or tests needs one short addendum with all IDs and
an updated checklist, never a second learning pass. If recording fails, report the blocker and keep the worktree.

Done when each phase's status matches the work done and the Errors table lists each error you hit.

## 3. Stage 1 review loop

Review is independent and read-only. Dispatch by harness:

- **Claude:** spawn one reviewer with the Agent tool (`subagent_type: general-purpose`); never use a
  branch-target `code-review` Skill (it detaches the shared checkout).
- **Antigravity (`agy`):** spawn a read-only `research` subagent via `invoke_subagent(TypeName="research")`
  inspecting the exact-head diff against `~/.agents/review-standards.md` and returning the `json stage1-findings`
  block (D18: never use `agy -p`/`agy acp`, and never fall back to `claude -p` / `mise run review:stage1`).
- **Codex:** submit every pre-push review to the two-tab agy pool (three parallel requests per tab) per
  `docs/pr-shipping-protocol.md`. Write under a hidden name in the queue, validate the fields and full SHA,
  then rename into place before notifying the reviewer. Use `review:stage1` only after the shepherd confirms >30 min unclaimed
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
**Verification budget (#844).** Use hk or doctor for repo state. Show a red and green run in the PR.
For net growth in `tests/`, `tasks/py/doctor_checks.py` or `tests/fixtures/doctor-canaries/`, justify the code logic
tested with a `Verification-Justification: <reason>` trailer in the final commit paragraph beside any `Co-Authored-By:`.

Batch review fixes into one push. Loop: commit, review that exact sha, fix every critical, high, and medium
finding, commit fixes, and review again (fan out diffs >~1,000 lines across read-only reviewers per the global
"Large reviews fan out" rule). Done when a round reports zero open critical, high, or medium.

## 4. Gates and commits

- For a quick lint use `hk check --step <name> <files>`. Run focused tests with `mise run py:test -- <paths>`.
  File arguments alone do not limit the pytest step. Leave the shipping gates intact.
- Fetch first and check `git merge-tree --write-tree HEAD origin/main` for conflicts before expensive gates
  on a main-targeting branch. Follow step 7 if a merge is needed. Keep the tree unchanged during the run.
- Compare the clean `git rev-parse --verify HEAD` with the reviewed SHA. Run
  `MISE_YES=1 mise run pr:verification-budget </dev/null` before waiting for a lane. Stop on failure.
  Restart on any SHA change. Pre-push rechecks the budget.
- Use the sanctioned launcher's `--slot` for shipping and finishing. Never touch lane files or wrap slots yourself.
  Check `mise run gate:slot --status`. Report exit 75 after a 30-minute wait to the lead for a possible
  one-use `--grant` per `docs/shipping/gate-slots.md`. Never retry blindly.
- Use a private directory for logs. Keep the normal process umask. Run gate commands and plan signing without a
  truncating pipe. Save the exit status before inspecting the complete log and return that status.
- Run `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` on that SHA. This covers hk,
  doctor and the selected tests. GitHub runs the full suite. When GitHub cannot cover it, the gate runs
  the full suite itself. See `docs/shipping/review-and-receipts.md` for `--full`, host checks and local mode.
  Targeted `py:test` takes a lane independently of receipts. Never use bare `uv run pytest`.
- Ship through the pinned main launcher in step 8. It releases the lane after a successful push, before waiting for CI.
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
  `reuse` is `{"result": "nothing-new"}`, or `new-code` with `needed`, `shared` and `tools` when the change adds or grows a
  script, wrapper, shim or hook, or uses mise or a jdx tool in a new way.
- `head` is the exact committed sha under review, so commit before each round.
- For any degraded last30days source, run `last30days-browser-fallback`. Mark the source
  error in the last30days note and add a `browser-<tool>` entry with visits and outcomes.
- Record Stage 1: `... agy-code-review-guard.py --record --review-report <stage1.md> --summary "..."`.
- Record Stage 2: `... --verify --run "<command that drives the changed behaviour, absolute paths>" --proof "<what you observed>"`.
  The guard executes `--run`. It must be able to fail (exit non-zero when a verdict
  is wrong); the protocol doc's Stage 2 section says which shapes it refuses and when `--red-run` is needed.

Done when both `--record` and `--verify` print `ok: true` with a `commit_sha` equal to the current HEAD.
Before shipping, check the reviewer route with `python3 -I -B tasks/py/pr_ship_receipts.py --repo . --draft-receipt`
from the worktree (add `--base wt/<parent>` for a stack). A missing independent review or reroute still blocks promotion.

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
| `rm -rf <path>` | `core.filesystem:rm-rf-general`, `core.filesystem:rm-rf-root-home` | For unattended work, use a fresh private `mktemp -d` directory per attempt. Report cleanup that needs the owner. |
| `eval "$X"`, `ssh pc eval "$X"`, `ssh pc "$CMD"` (a literal `ssh pc eval ls` passes) | `heredoc.posix:eval-dynamic`, `heredoc.posix:inline-launcher-unverified` | No `eval`: send a literal command (`ssh pc "uname -a"`) or `ssh pc bash -s < <abs script>` |
| `sleep 300` alone (any segment of 120 s or more), `while pgrep -f x; do sleep 20; done` | `custom.background_waiter:sleep-only-waiter`, `:pgrep-self-matching-waiter` | Start the long command once with the background option and wait for its completion notification; GitHub: `gh event listen ... --timeout` or `mise run gh:watch-run --run-id <run-id> --interval 60`; a process you did not start: one bounded `while kill -0 <pid>` loop. Also refused: a 120 s+ sleep inside real work and a bounded `pgrep -f` loop; put the long back-off in a script file |
| `HOME=/tmp/x <cmd>`, a "throwaway HOME" probe | `custom.probe_hermetic:home-override-without-env-i` | `mise run probe:hermetic -- <cmd>` (env -i; HOME, XDG, harness and mise state in scratch; exit 70 if live state changed) |
| `pkill -f x`, `git branch -d/-D`, `git checkout -- .` | `custom.mise_protect:broad-process-kill`, `core.git:branch-*`, `core.git:checkout-discard` | `kill <pid>` found with `pgrep`; `git branch -vv` then owner approval; for `git checkout -- .` ask the owner (`git stash` can be blocked by hooks) |

- After a block, use the safe form or report it to the lead; rewording the same command is off the table.
- A dcg evaluation timeout means the command did not run. Split the work into short probes or write a multi-line
  probe to a file and run it by literal path. Prepare GitHub text separately, then use a single literal `gh` call
  with `--body-file` where supported. The flag guard checks the whole command.
- A heredoc-script-hint hook names the redirect, process-substitution and launcher shapes before dcg blocks them.
- Push only through `pr:ship`.
- In a throwaway clone, global `hook.*` gitconfig still runs hk; set `HK=0`, `HK_SKIP_STEPS` or `hook.<name>.enabled=false`.
- For a throwaway mise install, use a private `HOME`, fresh paths for every `XDG_*` directory (including both
  directory lists), `MISE_CONFIG_DIR` and a `MISE_CEILING_PATHS` boundary below the real repo. Check
  `mise config ls`, `mise current` and `mise which uv` before trusting the isolation or the tool set.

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

## 8. Ship and stop at READY

`~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "<conventional title>" --body-file <file> </dev/null` (`--title` and `--body-file` apply when the branch has no PR yet).
For an upper layer, add `--base wt/<parent>` using the parent branch from Stage 1.
Include one checked PR line such as `- [x] post-task-learn rev-123 | prop-a applied here | prop-b queued | prop-c declined - already fixed`
or `- [x] post-task-learn rev-123 | no new proposals`. Use real IDs. Update the live body first on a reship.
End the PR body with the footer your harness supplies (step 4).
After each push run one batched fix round (`docs/shipping/review-and-receipts.md`): wait for every
reviewer on that sha (the pre-push review, bots, Stage 1); fix every critical/high
(P0/P1) and any medium the lead requires in one commit (back through steps 3 to 5, gates once); list the
other reviewers' remaining P2/medium/low/nit findings in one follow-up issue instead of reshipping (Stage 1
mediums are still fixed or rejected, as step 3 says). D110's two-round cap holds;
at the cap, or after three pushes for one cause, stop and report to the lead.

Before the push, `pr:ship` has one AI with allowance left review the change (Codex or Claude `/code-review`; two for risky files).
Only a blocker stops the push, once (exit 3): fix it, commit, and go back through steps 3 to 5, or, when it is wrong, run the same command
with `--blocker-answer '<why>'`. That text is public. Every other finding is in the PR comment. Fix one you confirm at its `path:line` in
the same batched fix round. Never reship for such a finding alone. Codex findings stay advisory (D259).
Before reporting READY, reply to every P1 on the PR with
`fixed` and the commit or a reason it does not apply. List each finding and answer in READY, a Codex P0 or P1 first.
If nobody reviewed, say why on the PR and in READY. Check the comment even when a different shipping tool created the PR.
A clean tree is not reviewed again at ship time. See "Pre-push review" in `docs/shipping/review-and-receipts.md`.

Write thread replies in `.planning/<PLAN_ID>/replies/`. Use one literal
`~/.local/bin/dotfiles-sanctioned gh:reply --pr N --comment-id ID --body-file F` call per reply.

When `pr:ship` prints READY, report the sha, review ID, dispositions and any `--closes-proposal` IDs to the lead, then stop.
Automatic watcher landing is off pending #1270. The lead or owner merges and finishes with
`~/.local/bin/dotfiles-sanctioned --slot pr:finish --pr N --sha <READY sha> ...` (see step 6, "`pr:finish` reference", in `docs/shipping/pr-finish.md`).

After landing, D20 sync runs automatically. Check `mise run sync:all --status` and leave manual steps to the lead
(`docs/shipping/lockstep-sync.md`).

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
- totals as printed by a command (`sort | uniq -c`, `jq length`), never counted by eye;
- commit sha, PR number and the READY line;
- review rounds, with each round's open count;
- gaps left;
- the recorded `post-task-learn` outcome and any proposals or recording blocker.

Done when each bullet is present; a missing bullet is a defect in the report.
