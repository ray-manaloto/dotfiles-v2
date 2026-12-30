# API credits

The owner's Claude, ChatGPT and Google AI plans each include a monthly API-credit grant. This page
records what those credits cover, the owner's policy for spending them (decisions D335 and D336, which
change D8, [#171](https://github.com/ray-manaloto/dotfiles-v2/issues/171), and D10,
[#213](https://github.com/ray-manaloto/dotfiles-v2/issues/213)), and how to check a balance. Balances
and per-run costs stay out of the repo.

## Policy (D335, D336)

- Agents may use all of the credit that the plans include, as long as there is useful work for it. No run
  needs its own approval, but every run has a budget, appears in its pool's ledger and can be stopped.
- Credit is never bought. Purchased credit never counts as usable, and automatic top-up stays off.
- Credit may pay for reviews, research and code. An agent writes only in its own worktree; the lead merges.
- Code of private repositories goes only to providers that the owner has approved for it.
- Rolled out so far, and what is left:
  1. [#139](https://github.com/ray-manaloto/dotfiles-v2/issues/139): a per-pool ledger, a monthly cap
     and `api:stop` (shipped; see [Ledger, caps and stopping](#ledger-caps-and-stopping)).
  2. Anthropic Message Batches for read-only bulk work: KB drafts, transcript mining, eval sweeps.
  3. Ended: the OpenAI triage and autofix pilot went away with our OpenAI review (D259).
  4. A capped Gemini API key, after the owner claims the Google developer credits.
  5. Coding agents on Anthropic and OpenAI credit: [`api:agent`](#a-coding-agent-on-credit).
  6. PR reviews on GitHub, on Anthropic and OpenAI credit (D343): [ai-pr-review.md](ai-pr-review.md).

## What each pool covers

All three pools are monthly grants. Unspent Anthropic and OpenAI credit expires at the end of each
billing cycle. Each Google grant lasts 12 months. Included credit is spent before purchased credit.

### Anthropic

Covered: the Messages API and the Message Batches API. `claude -p` and the Agent SDK are covered when you
run them yourself with a key from the linked Console organization. The FAQ says:

> Runs started by the Claude Code GitHub Action, an IDE extension or the Claude desktop app count as
> Claude Code usage, so API credits don't cover them, even with `-p`.

Do not strip the Action's entrypoint variables to get around this. Managed Code Review is billed separately and needs a
Team or Enterprise plan.
[API credits for subscribers](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)

### OpenAI

ChatGPT Pro and eligible Business seats get linked credits. Plus does not. Covered: Responses, Chat
Completions, the Agents SDK and Decisions. The help article excludes one use:

> This benefit does not cover Codex usage through API keys.

This means `codex exec`, or `openai/codex-action`, running on an API key. The credit covers "paid API
Platform usage billed to the linked organization", which includes the Responses API that OpenCode (`api:agent`) and the
Agents SDK (`api:code`) use. Neither page names those tools. With [data sharing](#openai-data-sharing) off,
eligible requests draw on the credit. When the free credit is
used up, requests go on against purchased credit if there is any, so our own limit has to stop them.
[Help Center](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions) ·
[Developer guide](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)

### Google

AI Ultra members get Google Developer Program credits each month. They can pay for the Gemini API (an AI
Studio key), Cloud Run, Firebase and Agent Platform, but not Antigravity's own quota. Claim them at
`me.developers.google.com/benefits` and choose a Cloud billing account. AI Studio needs a small prepay,
and the promotional credit is spent first.
[Developer Program benefits](https://developers.google.com/profile/help/benefits)

Under D18, lead-launched interactive agy tabs use the owner's consumer login. Headless
`agy -p` and `agy acp` mapper or judge loops remain prohibited.
[antigravity-cli#1493](https://github.com/google-antigravity/antigravity-cli/issues/1493) points
automated use to an API key or Google Cloud credentials instead. Set `"modelProvider": "gemini"` in
`~/.gemini/antigravity-cli/settings.json` and export `GEMINI_API_KEY`. Use a key restricted to the
Generative Language API, in its own project, with a spend cap and budget alerts. Hooks may not fire on
that path
([antigravity-cli#893](https://github.com/google-antigravity/antigravity-cli/issues/893),
[#1310](https://github.com/google-antigravity/antigravity-cli/issues/1310)), so check the guards before
relying on them.

## Ledger, caps and stopping

Every local paid run goes through one admission path, `mise run api:run`. `api:agent`, `api:review`
and `api:code` call it for you. Any other paid script, such as a batch job or a one-off research run, has to be
started through it:

```sh
mise run api:run --pool anthropic --budget-usd 5 --label kb-drafts -- python3 -I -B batch.py
```

- **Free credit.** For `anthropic` and `openai` the limit is what is left of the plan's own grants: the
  last balance reading (see [Checking a balance](#checking-a-balance)), without expired and purchased credit,
  less every run that our ledger settled after the reading or still holds. Costs up to an hour before the
  reading also count, because a bill can lag. A run is refused when its budget does not fit, and when the
  reading is missing, older than 48 hours or unreadable, or shows automatic top-up on. The reading
  exists only on the Mac host, so these two pools can be spent only there for now. OpenAI's page does not
  name the kind of a grant; one that lasts more than 35 days counts as purchased.
- **Caps.** `unix/home/.config/mise/assets/api/caps.toml` sets each pool's upper bound per calendar month in
  USD, two monthly grants for `anthropic` and `openai`. `google` has no balance reader, so its cap is the limit.
  `0` turns a pool off, and a missing or invalid file refuses every run. Only the owner changes it.
  Each checkout reads its own copy while the ledger is per machine, so a cap change is a reviewed
  commit like any other.
- **Cap groups.** A `[groups.<name>]` table in the same file (`pool`, `cap_usd`) is a monthly
  sub-cap shared by a set of runs in one pool. `mise run api:run --group <name>` reserves against the
  pool cap and the group cap under the same lock, and either one can refuse the run. A group that is
  missing, in another pool, or set to `0` or a non-finite number refuses the run, and so does an
  explicitly empty `--group ""` (omit the flag to run outside any group). A malformed
  `[groups]` table refuses every group run and makes `api:spend` report an error; runs outside a
  group are unaffected. No group is declared today.
  `api:spend` lists the groups after the pools, and the doctor row warns at 80% of a group
  cap too. Moving a group to another pool drops its earlier spend from the group total, so change a
  group's pool only at a month boundary.
- **Admission.** Under one file lock, `api:run` reserves the whole `--budget-usd` in that pool's
  ledger for the current UTC month. It refuses the run if the reservation would pass the free credit or the cap, if
  `api:stop` is in effect, or if the ledger is locked, unreadable or corrupt.
- **Settlement.** A child can write its real cost as `{"usd": N}` to `$API_LEDGER_SETTLE_FILE`; it
  is taken as-is only when the child exits 0. `api:review` does this when `claude -p` reports a
  positive cost, including a run that claude stopped at `--max-budget-usd`, which still bills the
  turn that crossed it, and a refused or cut reply. The whole budget is charged instead when there is
  no report, the report is not a finite non-negative number, or the file is a symlink. A child that failed or was killed is
  charged the budget unless its report is higher, so a report can raise that charge but never lower
  it. A run that dies before settling keeps its whole reservation, so the ledger can over-count but
  never under-count. Spend counts in the UTC month of the reservation, even when the run finishes in
  the next month. When the child exits, anything it left running in its process group is killed. A
  reported cost above the reservation is recorded as reported, never clamped, and `api:run` prints
  a `WARNING` with the overrun (logged as `api_run_overrun`), because the pool can pass its cap by
  that amount.
- **Stopping.** `mise run api:stop` refuses new runs and sends SIGTERM, then SIGKILL after
  `--grace-sec`, to every live run's process group. It matches on pid and process start time, so a
  reused pid is never signalled. It still works when the ledger has damaged lines or the lock is
  stuck, and a run that starts while the stop is being set kills itself. `mise run api:stop --clear`
  lets runs start again.
- **Spend.** `mise run api:spend` prints each pool's settled and reserved spend against its cap. The
  warn-only `api-spend` doctor row flags a pool at 80% of its cap, a stop in effect, or an unreadable
  ledger.

The ledger lives under `$XDG_STATE_HOME/dotfiles-v2/api-ledger/` on each machine. It does not see
runs on other hosts. Bound those with each provider's project budget or spend limit.

## A coding agent on credit

`mise run api:agent` runs one write-capable agent in one worktree:

```sh
mise run api:agent --pool openai --worktree ../my-task --prompt-file task.txt --max-budget-usd 3
```

- **Agents.** `--pool anthropic` runs `claude -p` with the same guards as `api:review`. `--pool openai` runs
  OpenCode on the Responses API.
- **Worktree.** It has to be the root of a clean, linked Git worktree. The check includes untracked
  files even if Git is configured to hide them, and refuses files marked `skip-worktree` or
  `assume-unchanged`. A second `api:agent` run in that worktree is refused until cleanup and reporting
  finish. The agent leaves its changes uncommitted for you to review, test and commit.
- **Containment.** The agent runs behind a strict fnox proxy, inside a macOS sandbox. It can write only the
  worktree and two folders of its own, cannot read the rest of your home folder or the environment of your other
  processes, and reaches only the provider's API through the proxy. It cannot fetch packages or push.
  Claude can read the shared Git directory, including local branches and Git configuration. Keep logins
  out of that configuration. OpenCode cannot read the shared Git directory.
  The worktree's `.git` and pre-existing ignored paths are read-only. The agent cannot rename their parents.
  Ignored files are hidden except for installed dependencies in `node_modules` and the Python runtime
  in `.venv` (`pyvenv.cfg`, `bin`, `lib` and `lib64`). Keep private files out of those readable locations.
  This lets the agent run `.venv/bin/python -m pytest` even when the environment has its own `.gitignore`.
  A repository with submodules is refused. When the run ends, the runner stops leftover processes. In its
  shell, `mktemp` fails; `$TMPDIR` works.
  fnox's own sandbox is not used, because on macOS it can open either no local port or all of them, and
  OpenCode needs one. Git status checks run in a read-only sandbox with filters disabled, including
  the initial check for `--dry-run`.
- **Budget.** `--max-budget-usd` (at most 25) is reserved first. Claude stops itself at the budget. OpenCode has no such
  limit, so the task adds up the cost that OpenCode reports for each step in decimal and stops it before the next step of the same
  size would pass the budget. A single step that costs much more than the one before it can still go over; the run then
  fails, and the ledger books the real cost. A step without a cost stops the run. Commands that the agent runs do not get the proxy's
  password, so a script or test cannot make paid calls beside the budget. That stops mistakes; an agent that attacks
  its own CLI is not ruled out, so give it no task text from people you do not trust. The OpenCode time limit
  applies until its process exits, even if output stops first.
- **Output.** `--json` prints the cost, the changed files (new git-ignored files as `!!`) and the path of the answer.
  If the agent raises an exception, the runner reports edits or says that it could not list them.
  After cancellation, check the worktree yourself with `git status --untracked-files=normal`.

### OpenAI data sharing

Sharing is off for all projects so eligible usage draws on the included credit.
If sharing is enabled, [OpenAI's terms](https://help.openai.com/en/articles/10306912) apply.

- **Privacy.** With sharing enabled, OpenAI may use prompts and code to evaluate and train its models.
  Send only public code regardless of that setting. `api:agent --pool openai` and `api:code` refuse a worktree whose `origin` is not a public GitHub repository.
  `api:agent` also closes the repository's git folder to OpenCode, because it holds every local branch; so `git` does not
  work in its shell.
  Neither check sees what else is in the worktree, such as private text in the prompt or in commits that are not pushed, and `api:run --pool openai`
  checks nothing.
- **Credit.** With sharing enabled, requests inside the daily allowance cost nothing and do not draw on the credit. The usage page counts them
  as "Data sharing incentive tier". Only what goes beyond the allowance is billed at normal rates.
- **Ledger.** `api:run` books the list price that OpenCode reports, also for free requests. So the ledger can show more
  than OpenAI charges; a new balance reading corrects the free credit, not the monthly cap.

Only the owner changes this setting, under Organization, Data controls, Sharing.

`api:code` (see [responses-coding-profile.md](responses-coding-profile.md)) stays for edits to a fixed list of files.

## Checking a balance

- **Anthropic:** run `mise run api:balance`. It reads the Console balance and expiry through the browse
  extension, and no cookie leaves Chrome. The Admin API is not available to individual Console accounts
  (see #172).
- **OpenAI:** run `mise run api:openai-balance [--json]`. It opens a background tab on the signed-in
  billing overview (`platform.openai.com/settings/organization/billing/overview`) through the browse
  extension, then the credit grants page, reads only the visible page text and closes the tab. It reads no cookie, local storage or
  bearer token and never calls `api.openai.com`. `--json` prints `{ok: true, total_usd, next_expiry_usd,
  next_expiry_at, auto_reload, grants, read_at}` (`grants` lists every grant with its dates; it and `auto_reload` are
  `null` when they cannot be read; `next_expiry_at` is a `YYYY-MM-DD` date; the two expiry fields are `null` only
  for a zero or negative balance) or `{ok: false, error}` with exit status 1. It fails closed on a sign-in page, a layout
  that does not match, or more than one candidate number, and reads nothing when Chrome is not running.
  The Mac host is the only place it runs: a guest without the browse CLI exits 1 with
  `{ok: false, error: "the browse CLI is not installed ..."}`. The daily `console-balance` job (`docs/herdr-mods.md`) keeps the result. Very small runs do not show up on the page.
- **Google:** open the Cloud Billing report for the project linked to the credits.

`mise run env:quota` shows the Anthropic and OpenAI credit in a list of its own (`credits` in `--json`), from the two files
that the daily job writes. It never opens a browser, and never adds a credit to a subscription. *Usable* is what `api:run`
would allow: the smaller of the free credit left, less what our ledger spent since the reading, and what our monthly cap
leaves. A reading older than 48 hours, or none, is unknown, so every machine but the Mac host shows unknown. OpenAI names
the day of an expiry, not the hour, so that credit stops counting when the day begins (UTC).

## Notes

- `ERR_KEY_REJECTED` means that the provider refused the API key: it expired, was revoked or is wrong. Only the owner can
  replace it. `ANTHROPIC_RUNNER_API_KEY` and `OPENAI_CODING_API_KEY` in `dotfiles/dev_personal` are references to
  `dotfiles/pc`, and `secret:set --replace` refuses to overwrite a reference. So the owner stores the new key in their own terminal:
  `pbpaste | mise run secret:set --replace --owner --project dotfiles --config pc <name>`.
- Run hk and `git commit` outside the api-credit proxy. Its strict egress blocks hk's preset fetch.

## Command-line tools

Use interactive coding agents on subscriptions for open-ended work, and stateless API CLIs for
defined jobs from scripts:

- **`agy`:** interactive coding agent on the Google AI Ultra subscription (D18), not paid from API
  credits. The deprecated `@google/gemini-cli` (`gemini`) stays out because Google AI Pro and Ultra
  moved to Antigravity on 18 June 2026.
- **`gemini-api`:** stateless Gemini API CLI (`github:google-gemini/gemini-api-cli`) for scripted
  jobs—long PDF and media analysis (`analyze`), image/audio/video generation, transcription,
  structured decisions (`decide`), and managed agents (`agent`)—billed to Google API credits.
- **`ant`:** Anthropic API CLI (`aqua:anthropics/anthropic-cli`) for direct Messages and Message
  Batches calls from scripts, billed to Claude API credits.
- **`openai`:** OpenAI API CLI (`github:openai/openai-cli`) for direct Responses, Files, and Admin
  API calls from scripts, billed to OpenAI API credits (never Codex CLI usage).

Every paid call from a local script runs through `mise run api:run --pool <google|anthropic|openai>
--budget-usd <usd> -- ...` so the monthly spending limit applies; CI jobs are bounded by each
provider's project budget instead. `api:stop` stops only the local process group—cancel server-side
Message Batches or background managed agents at the provider (for example, `gemini-api agent cancel
<run-id>`).
