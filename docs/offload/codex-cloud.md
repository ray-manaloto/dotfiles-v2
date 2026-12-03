# Codex Cloud leaf tasks

Use the published dotfiles-v2 environment for supervised, secret-free work on this repository. It uses the standard image, a manual setup command of `python3 --version`, empty secrets and environment variables, and disabled agent internet access. Send one self-contained task at a time under the ChatGPT subscription and project decisions D8 and D18. Plan and workspace limits apply. Always-on dots have separate eligibility and can consume Codex allowance when they start work. [Codex Cloud](https://learn.chatgpt.com/docs/cloud) · [Project decisions](../decisions/decisions-log.md) · [Plan limits](https://learn.chatgpt.com/docs/pricing) · [Dots availability](https://learn.chatgpt.com/docs/dots)

## Dispatch

On web, desktop or mobile, choose **Work in > Cloud**, select the published dotfiles-v2 environment, and send the task. This is the dispatch route while the installed CLI is older than stable 0.175 or is a prerelease. The smoke reports that route and exits without launching a tab.

On stable 0.175 or later, agents open a watched tab in the active Herdr space running `codex --no-daemon --cloud --env <published-id> <task>`. To dispatch the read-only smoke, set `OFFLOAD_CODEX_ENV_ID` to the full published environment ID and run:

```sh
mise run offload:codex:smoke
```

The tab sends the probe and stays open for supervision. Confirm the remote response includes `job: 55`, an architecture and the perf-counter status. A successful tab launch records dispatch only.

## CLI 0.173 evidence

The web picker returned the published configuration from `/api/codex-cloud/v1/environment-configs` with `omitDraft`. On the same personal Pro account, CLI 0.173.0 resolved the full ID against the legacy `/wham/environments` catalog and returned "environment not found". No task was created. Upstream removed the legacy cloud command and introduced interactive dispatch for saved environments. [Upstream reproduction and CLI changes](https://github.com/openai/codex/issues/50182#issuecomment-7390402399) · [Legacy command removal](https://github.com/openai/codex/pull/65173)
