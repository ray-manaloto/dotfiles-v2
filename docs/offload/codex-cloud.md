# Codex Cloud leaf tasks

Use the published dotfiles-v2 environment for supervised, secret-free work on this repository. It uses the standard image, a manual setup command of `python3 --version`, empty secrets and environment variables, and disabled agent internet access. Send one self-contained task at a time under the ChatGPT subscription and project decisions D8 and D18. Plan and workspace limits apply. Always-on dots have separate eligibility and can consume Codex allowance when they start work. [Codex Cloud](https://learn.chatgpt.com/docs/cloud) · [Project decisions](../decisions/decisions-log.md) · [Plan limits](https://learn.chatgpt.com/docs/pricing) · [Dots availability](https://learn.chatgpt.com/docs/dots)

## Send a task

On web, desktop or mobile, choose **Work in > Cloud**, select the published dotfiles-v2 environment, and send the task. This is the route while the installed CLI is older than stable 0.175 or is a prerelease. The smoke then prints that advice and exits without launching a tab.

On stable 0.175 or later, agents open a watched tab in the active Herdr space running `codex --no-daemon --cloud --env <published-id> <task>`. To run the read-only smoke in a watched tab, set `OFFLOAD_CODEX_ENV_ID` to the full published environment ID and run:

```sh
mise run offload:codex:smoke
```

The tab carries the probe as its task and stays open for supervision.

## Verify the result

Check the selected published environment against the setup above before sending one public task. A successful smoke can mean advice only on an older or prerelease client. On a supported stable client the launcher confirms that Herdr accepted a tab request. Verify the answer in that task, including `job: 55`, architecture, counter status and an unchanged checkout in the Cloud task. If contact is lost, reopen that same conversation with `codex --no-daemon resume --cloud` before considering any new work.

The watched option is `--cloud`, interactive since [0.174](https://github.com/openai/codex/releases/tag/rust-v0.174.0). The old `cloud` and `apply` commands were removed. Since [0.175](https://github.com/openai/codex/releases/tag/rust-v0.175.0) an attached `exec --cloud` client can stream JSON events. This is a separate capability from the watched tab. A thread ID alone cannot prove completion. Local sandbox and schema switches are rejected with `--cloud` and cannot enforce a read-only Cloud answer.

## CLI 0.173 evidence

CLI 0.173.0 looked the published environment up in the old catalog, returned "environment not found" and created no task. [Upstream reproduction](https://github.com/openai/codex/issues/50182#issuecomment-7390402399) · [Legacy command removal](https://github.com/openai/codex/pull/65173)
