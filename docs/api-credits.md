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
     and `api:stop`. No standing run starts until this ships.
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
workflow's Codex generator is not.
[Help Center](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions) ·
[Developer guide](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)

### Google

AI Ultra members get Google Developer Program credits each month. They can pay for the Gemini API (an AI
Studio key), Cloud Run, Firebase and Agent Platform, but not Antigravity's own quota. Claim them at
`me.developers.google.com/benefits` and choose a Cloud billing account. AI Studio needs a small prepay,
and the promotional credit is spent first.
[Developer Program benefits](https://developers.google.com/profile/help/benefits)

Agents must not drive `agy` on the owner's consumer login.
[antigravity-cli#1493](https://github.com/google-antigravity/antigravity-cli/issues/1493) points
automated use to an API key or Google Cloud credentials instead. Set `"modelProvider": "gemini"` in
`~/.gemini/antigravity-cli/settings.json` and export `GEMINI_API_KEY`. Use a key restricted to the
Generative Language API, in its own project, with a spend cap and budget alerts. Hooks may not fire on
that path
([antigravity-cli#893](https://github.com/google-antigravity/antigravity-cli/issues/893),
[#1310](https://github.com/google-antigravity/antigravity-cli/issues/1310)), so check the guards before
relying on them.

## Checking a balance

- **Anthropic:** run `mise run api:balance`. It reads the Console balance and expiry through the browse
  extension, and no cookie leaves Chrome. The Admin API is not available to individual Console accounts
  (see #172).
- **OpenAI:** open Settings, then Billing, then Credit grants in the platform dashboard. Very small runs
  don't show up there.
- **Google:** open the Cloud Billing report for the project linked to the credits.

## Notes

- Before a live run, make sure auto-reload is off and no purchased credit is waiting, so that a run stops
  at zero instead of charging a card.
- Run hk and `git commit` outside the api-credit proxy. Its strict egress blocks hk's preset fetch.
