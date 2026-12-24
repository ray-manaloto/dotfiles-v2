# API credits

The owner's Claude, ChatGPT and Google AI plans each include a monthly API-credit grant. This page
records what those credits cover, the owner's policy for spending them (decision D10,
[#213](https://github.com/ray-manaloto/dotfiles-v2/issues/213), which refines D8,
[#171](https://github.com/ray-manaloto/dotfiles-v2/issues/171)), and how to check a balance. Balances
and per-run costs stay out of the repo.

## Policy (D10)

- Each credit pool gets a standing monthly cap. A run under its pool's cap needs no separate owner
  approval if it is read-only or advisory, appears in that pool's ledger, and can be stopped.
- Write-capable coding agents run on subscriptions, not credits.
- Do not spend credits just because a grant is about to expire.
- Roll out in this order:
  1. [#139](https://github.com/ray-manaloto/dotfiles-v2/issues/139): a per-pool ledger, a monthly cap
     and `api:stop` (shipped; see [Ledger, caps and stopping](#ledger-caps-and-stopping)).
  2. Anthropic Message Batches for read-only bulk work: KB drafts, transcript mining, eval sweeps.
  3. OpenAI Decisions triage, and the PR autofix generator moved from Codex to a direct Responses call.
     The pilot cap is $1 per PR and $10 per month, and a person merges every fix.
  4. A capped Gemini API key, after the owner claims the Google developer credits.

## What each pool covers

All three pools are monthly grants. Unspent Anthropic and OpenAI credit expires at the end of each
billing cycle. Each Google grant lasts 12 months. Included credit is spent before purchased credit.

### Anthropic

Covered: the Messages API and the Message Batches API. `claude -p` and the Agent SDK are covered when you
run them yourself with a key from the linked Console organization. The FAQ says:

> Runs started by the Claude Code GitHub Action, an IDE extension or the Claude desktop app count as
> Claude Code usage, so API credits don't cover them, even with `-p`.

Do not strip the Action's entrypoint variables to get around this. `claude-pr-review.yml` calls the
Messages API directly, so its runs are covered. Managed Code Review is billed separately and needs a
Team or Enterprise plan.
[API credits for subscribers](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)

### OpenAI

ChatGPT Pro and eligible Business seats get linked credits. Plus does not. Covered: Responses, Chat
Completions, the Agents SDK and Decisions. The help article excludes one use:

> This benefit does not cover Codex usage through API keys.

This means `codex exec`, or `openai/codex-action`, running on an API key. `mise run api:code` (the
Agents SDK on Responses) and the PR reviewer (Responses with Decisions triage) are covered. The autofix
workflow and `mise run api:autofix` generate patches with one Responses call (`autofix_responses.py`,
`autofix_transport = "responses"`), so they are covered too; the former `openai/codex-action`
generator was not.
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

Every local paid run goes through one admission path, `mise run api:run`. `api:review` and `api:code`
call it for you. Any other paid script, such as a batch job or a one-off research run, has to be
started through it:

```sh
mise run api:run --pool anthropic --budget-usd 5 --label kb-drafts -- python3 -I -B batch.py
```

- **Caps.** `unix/home/.config/mise/assets/api/caps.toml` sets each pool's standing monthly cap in USD.
  `0` turns a pool off, and a missing or invalid file refuses every run. Only the owner changes it.
  Each checkout reads its own copy while the ledger is per machine, so a cap change is a reviewed
  commit like any other.
- **Cap groups.** A `[groups.<name>]` table in the same file (`pool`, `cap_usd`) is a monthly
  sub-cap shared by a set of runs in one pool. `mise run api:run --group <name>` reserves against the
  pool cap and the group cap under the same lock, and either one can refuse the run. A group that is
  missing, in another pool, or set to `0` or a non-finite number refuses the run, and so does an
  explicitly empty `--group ""` (omit the flag to run outside any group). A malformed
  `[groups]` table refuses every group run and makes `api:spend` report an error; runs outside a
  group are unaffected. `openai-pilot` ($10 a month) holds the D10 item 3 pilot (Decisions
  triage and the Responses autofix generator): `api:triage` and `api:autofix` reserve under it.
  `api:spend` lists the groups after the pools, and the doctor row warns at 80% of a group
  cap too. Moving a group to another pool drops its earlier spend from the group total, so change a
  group's pool only at a month boundary.
- **Admission.** Under one file lock, `api:run` reserves the whole `--budget-usd` in that pool's
  ledger for the current UTC month. It refuses the run if the reservation would pass the cap, if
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
  that amount. `api:triage` and `api:autofix` set their minimum budget to cover their worst case.
- **Stopping.** `mise run api:stop` refuses new runs and sends SIGTERM, then SIGKILL after
  `--grace-sec`, to every live run's process group. It matches on pid and process start time, so a
  reused pid is never signalled. It still works when the ledger has damaged lines or the lock is
  stuck, and a run that starts while the stop is being set kills itself. `mise run api:stop --clear`
  lets runs start again.
- **Spend.** `mise run api:spend` prints each pool's settled and reserved spend against its cap. The
  warn-only `api-spend` doctor row flags a pool at 80% of its cap, a stop in effect, or an unreadable
  ledger.

### Local autofix

`mise run api:autofix --pr N` is the capped local form of the OpenAI PR autofix. It reads the PR's
`openai-review-auto-…-ready` artifact for the current head (`--head <sha>` picks an earlier reviewed
head, and `--findings <file>` uses local findings in the same shape instead). It builds the prompt
with the trusted `autofix.py` from this checkout, then calls `autofix_responses.py` on the Responses
API under `api:run --pool openai --group openai-pilot`. The adapter reports no cost, so the whole `--budget-usd` (default
`1.0`) is charged. A 200 KB prompt cap and the 12,000-token output cap bound the worst case at $0.52,
and a smaller `--budget-usd` is refused. The result is only a patch file, checked against the reviewed
head; `--out` copies it out only after a successful run, and must not be a symlink. It is never applied,
committed or pushed. `--dry-run` stops before any OpenAI request.

### Local triage

`mise run api:triage --pr N` returns triaged advisory findings for an open PR's current head, in the
shape `api:autofix --findings` takes. It picks the path per PR:

- **Reuse ($0).** If CI already reviewed this exact base and head, it copies that `findings.json`. Like
  the autofix workflow, it takes the newest unexpired `openai-review-auto-<pr>-<base>-<head>-*`
  artifact by exact name, requires a successful `pull_request_target` run of `openai-pr-review.yml`
  for that head, and checks the content (PR, base, head, completed triage, findings exactly when
  `ready`). An `untriaged` artifact, or none, falls through to a local review. So does a failed
  lookup step (artifact list or its parse, artifact metadata, workflow run, download), which names
  the step, and an artifact from any other workflow run, which is named too. That fallback is the
  paid local path (or the free collection pass with `--dry-run`); a verified artifact whose content
  does not match is refused (exit 2) instead, since that points to tampering.
- **Local.** Otherwise (or with `--local`) it runs the trusted `review.py` from this checkout: the
  Responses review, then Decisions triage. A first pass with no credentials records the PR's GitHub
  reads through `gh` and stops at the first OpenAI request, so a PR the reviewer would decline (closed,
  moved, private without `--allow-private`, too large) costs nothing. The second pass runs under
  `api:run --pool openai --group openai-pilot` inside the strict-egress `api-review` fnox proxy, serves
  GitHub reads only from the recording, and fails on any unrecorded one.

The local run settles at the cost metered from OpenAI's reported token usage times 1.25. If any
OpenAI response lacks usage, or the run fails, the whole `--budget-usd` (default `1.0`) is charged. Four
review chunks and four Decisions requests bound the metered worst case at $0.49, which settles at
$0.612 after the 1.25 margin, so a budget under `0.62` is refused. `--dry-run` stops after the free
collection pass. Nothing is posted to the PR. The result line counts the findings that passed
triage, those held below the thresholds, and the files the reviewer skipped, naming up to five
skipped files with their reason. When a multi-chunk review exceeds the 16-finding cap, it also
prints how many lower-severity findings the cap omitted. The local replay line reports only the
metered cost, and the CI-reuse line names only the reused artifact, so each count prints once.

The ledger lives under `$XDG_STATE_HOME/dotfiles-v2/api-ledger/` on each machine. It does not see
CI workflows (`openai-pr-review.yml`, `openai-pr-autofix.yml`, `claude-pr-review.yml`) or runs on other
hosts. Bound those with each provider's project budget or spend limit.

## Checking a balance

- **Anthropic:** run `mise run api:balance`. It reads the Console balance and expiry through the browse
  extension, and no cookie leaves Chrome. The Admin API is not available to individual Console accounts
  (see #172).
- **OpenAI:** run `mise run api:openai-balance [--json]`. It opens a background tab on the signed-in
  billing overview (`platform.openai.com/settings/organization/billing/overview`) through the browse
  extension, reads only the visible page text and closes the tab. It reads no cookie, local storage or
  bearer token and never calls `api.openai.com`. `--json` prints `{ok: true, total_usd, next_expiry_usd,
  next_expiry_at, read_at}` (`next_expiry_at` is a `YYYY-MM-DD` date; the two expiry fields are `null` only
  for a zero or negative balance) or `{ok: false, error}` with exit status 1. It fails closed on a sign-in page, a layout
  that does not match, or more than one candidate number, and reads nothing when Chrome is not running.
  The Mac host is the only place it runs: a guest without the browse CLI exits 1 with
  `{ok: false, error: "the browse CLI is not installed ..."}`. The usage-limits panel's cache helper (in the panels repo) is to call
  this task (`mise run -q api:openai-balance --json`) next to `api:balance`; until it does, the daily job (`docs/herdr-mods.md`) refreshes only the Claude balance, so OpenAI is read on demand. The pitchfork job and its
  `console-balance-job` doctor check are unchanged here. Very small runs do not show up on the page.
- **Google:** open the Cloud Billing report for the project linked to the credits.

## Notes

- Before a live run, make sure auto-reload is off and no purchased credit is waiting, so that a run stops
  at zero instead of charging a card.
- Run hk and `git commit` outside the api-credit proxy. Its strict egress blocks hk's preset fetch.
