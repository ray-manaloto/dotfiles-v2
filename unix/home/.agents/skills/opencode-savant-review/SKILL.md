---
name: opencode-savant-review
description: >-
  Use when running temporary advisory dual-pass reviews (D136/D141) via the
  ephemeral read-only OpenCode SubQ Savant 1.4 Free (max) `savant` subagent:
  Pass 1 `@egm-adversarial-review` on PR plans and Pass 2 plain-prompt
  pre-push code review before GHA CI/CD, with automatic fail-open skip on
  retirement or rate limits.
metadata:
  upstream-kind: original
---

# Temporary OpenCode SubQ Savant 1.4 Free Review (`D136`/`D141`)

Advisory, fail-open dual-pass review while `opencode/subq-savant-1.4-free` stays listed in `opencode models` (modeled on free GHA bots per `D3` and `D24`; never blocks pushes or merges, never feeds Stage 1/2 machine receipts). Each pass is a fresh headless spawn of the dotfiles-canonical `savant` agent (`~/.config/opencode/agents/savant.md`, model `opencode/subq-savant-1.4-free#max` pinned in-file, edit/shell/subagent denied) — no standing tab, no callback wire protocol.

## Guardrails

1. **Always fail open (`D3`, `D24`):** the wrapper probes first and classifies every non-delivered outcome as a skip (retired, 429, timeout, error, unable). Skips are logged and the caller proceeds; never retry. Retirement evidence is an absent ID after `opencode models` exits 0 (twice consecutively, or owner confirmation via `#679`); a missing binary, nonzero probe exit, or probe timeout is a temporary skip, not retirement.
2. **Read-only:** the agent file denies `edit`, `shell`, `subagent`, and `question` outright. Prompts carry only repo-relative paths (never absolute home paths) with cwd = the worktree. Callers still record pre-pass `git status --short`, `git rev-parse HEAD`, and `git show-ref` and re-verify them afterwards. Verified live 2026-12-10: the `edit` tool is absent from the savant toolset, an attempted edit writes nothing, an attempted shell command is not run and creates nothing, and `session export` shows `model.id = subq-savant-1.4-free` on the pinned `#max` agent. The `savant-agent` doctor check additionally re-probes daemon-resolved permissions on live runs.
3. **Privacy:** free-tier requests are retained for misuse review and the hosted model reads the artefacts it is pointed at. Before either pass, locally inspect and scan the target: manual inspection for the git-ignored plan, and for Pass 2 both the exact saved patch through `betterleaks stdin --config .betterleaks.toml --no-banner` and `mise run privacy:scan --outgoing` (betterleaks finds secrets; the privacy scan also catches private hostnames and home-directory paths). Redact or skip (fail open) if any unredacted secret, token, private hostname, or local home-directory path remains.
4. **Receipts:** the wrapper appends one structured entry per pass to the scratch `.planning/<PLAN_ID>/reviews/savant-verdicts.md` (advisory only). Append those entries to `stage1.md` prose only after the final Stage 1 report (with its `stage1-findings` block) exists. Never `--record` Savant output; it never alters Stage 1 `Done` or `D110`'s 2-round cap, and no gate reads it.

## Wrapper usage

```sh
# Probe (also run internally at every pass start; bare ID, exact-line match)
# exit 0 listed | 3 absent-after-models-exit-0 (retirement) | 6 temporary failure
python3 ~/.agents/skills/opencode-savant-review/scripts/run_savant.py probe

# Pass 1 (cwd = worktree; plan path repo-relative)
python3 ~/.agents/skills/opencode-savant-review/scripts/run_savant.py pass1 \
  --plan .planning/<PLAN_ID>/task_plan.md --slug <slug>

# Pass 2 (cd to the worktree: patch, config and wrapper paths are worktree-relative;
# full BASE/HEAD SHAs. Dispatch only after both scans pass and manual inspection
# clears the exact saved patch; otherwise log a skip and continue locally)
cd <wt>
git diff "$BASE_SHA...$HEAD_SHA" > .planning/<PLAN_ID>/reviews/pass2.patch
betterleaks stdin --config .betterleaks.toml --no-banner < .planning/<PLAN_ID>/reviews/pass2.patch &&
  mise run privacy:scan --outgoing &&
  python3 ~/.agents/skills/opencode-savant-review/scripts/run_savant.py pass2 \
    --patch .planning/<PLAN_ID>/reviews/pass2.patch \
    --base "$BASE_SHA" --head "$HEAD_SHA" --slug <slug>
```

The wrapper spawns `opencode --standalone run --archived --agent savant --format json <prompt>` with a 900s timeout (never `--auto`), writes `reviews/pass{1,2}.jsonl|.err|.exit`, extracts the text parts, classifies (delivered / skip-retired / skip-429 / skip-timeout / skip-error / skip-unable), appends the verdict entry, and prints one JSON payload. Wrapper exit codes: `0` delivered, `3` retired, `4` rate-limited, `5` timeout, `6` error/unable — callers treat `3`/`4`/`5`/`6` identically: log one skip line, proceed. The wrapper is synchronous; for parallel-at-ship use the caller launches it through its own background mechanism. Reserve bare `/review` for human-supervised interactive sessions (its `$ARGUMENTS` interpolation drops the guardrails automated Pass 2 relies on).

## Sequencing

1. **Pass 1** after the plan is privacy-checked, before implementation (skip if already EGM-reviewed). Incorporate confirmed plan flaws pre-coding.
2. **Pass 2** immediately after commits exist on `wt/<slug>` and the patch is saved and scanned — launch the wrapper detached, concurrently with independent Stage 1 and the `pr:ship-gates` run in task-agent-brief step 4. **Never dispatch after READY.**
3. Collect before `pr:ship`: approval → proceed; verdict or skip logged within the remaining 900s budget → proceed. The READY claim waits for verdict-or-timeout-logged, never past budget. A timeout is a logged skip, not a block.

## Severity policy

- **critical/high** (confirmed at `path:line` by caller re-check): fix cycle before merge — new commit, scoped gates + Stage 1 round per `D110`; a Savant re-run on the new head is advisory-optional (quota), never a loop gate.
- **medium:** lead judgment — fix now if cheap or in a risky area, else file a follow-up issue and note it in `savant-verdicts.md` pre-merge.
- **low/nit:** follow-up GitHub issue only; never reship solely for low/nit.
- **Late verdict** (arrives post-push): same triage (crit/high confirmed ⇒ fix commit before merge; medium ⇒ judgment; low/nit ⇒ issue). No automatic reship.

## Retirement (`#679`)

When the probe reports the model retired (absent after `opencode models` exit 0, twice consecutively, or owner confirmation), do a 1-commit teardown: delete `agents/savant.md` + its sync line, delete this skill dir + `tests/test_opencode_savant_review.py` + the renamed config entry + `tests/fixtures/doctor-canaries/savant-agent/`, remove the `savant-agent` hk step (fast + pre-push) in `hk.pkl`, the `[doctor.checks.savant-agent]` entry in `mise/conf.d/doctor-reviewer.toml`, and `check_savant_agent` with its subparser/dispatch in `tasks/py/doctor_checks.py`, remove the D-bullets in `AGENTS.md` / `task-agent-brief` / `egm-adversarial-review` / `review-and-receipts.md`, add a new `D<N>` superseding the ephemeral-mechanism row, and close `#679`. The dormant agent file harms nothing in repos that never spawn it.

Rollout note: after the first successful ephemeral pass, close the live `review-savant` tab, remove stale skill symlinks, and run `mise run bootstrap:skills`.
