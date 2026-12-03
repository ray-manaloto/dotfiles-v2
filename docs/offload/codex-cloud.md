# Codex cloud leaf tasks

Use the native, mise-bootstrapped Codex CLI with a ChatGPT subscription for supervised work on one self-contained change or read-only check. Keep D8 and D18 in force. Use one requested task per submission and leave API-credit work and headless agent loops outside this workflow. [Project decisions](../decisions/decisions-log.md)

Create the dotfiles-v2 environment with repository access limited to this repo, the standard image, manual setup script `python3 --version`, empty credential and environment-variable lists, and agent internet access disabled. The legacy environment runs setup with internet access, removes setup secrets before agent execution, and may reuse a cached container. The current web environment UI can differ. Verify that the environment ID is selectable by the subscription CLI. [Cloud environment settings](https://learn.chatgpt.com/docs/environments/cloud-environment) · [Current environments](https://learn.chatgpt.com/docs/environments/cloud-environments)

```sh
OFFLOAD_CODEX_ENV_ID=your-environment-id mise run offload:codex:smoke
codex cloud status TASK_ID
```

The CLI submits one task against main. The smoke waits for a result file in the remote diff and validates its invocation ID, arithmetic result and counter status. It prints the result without applying the diff. Use the printed task ID to inspect a timeout. Availability and allowances depend on the signed-in plan and workspace. A dot is a separate always-on agent available on eligible Pro and Business plans, with additional workspace and regional rules. Work or Codex tasks started by a dot consume those products' limits. [Plan limits](https://learn.chatgpt.com/docs/pricing) · [Dots availability](https://learn.chatgpt.com/docs/dots)

## Published environments and CLI 0.173

The owner verified that the web picker and CLI used the same personal Pro account. The web picker returned the published dotfiles-v2 configuration from `/api/codex-cloud/v1/environment-configs` with `omitDraft`. Its ID has the form `<account_id>~asenvcfg_<configuration_id>`. CLI 0.173.0 resolves both IDs and labels against the legacy `/wham/environments` catalog. That catalog contained only an older environment. One live submission using the full published ID returned "environment … not found" before creating a task. [CLI 0.173.0 environment resolution](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/cloud-tasks/src/env_detect.rs)

To retest on the next stable CLI, run the same smoke with the full published ID in `OFFLOAD_CODEX_ENV_ID`. It attempts one submission on every invocation. With stable 0.173.x, the specific missing-environment response for a new-style ID reports `unsupported by CLI 0.173 (legacy catalog)` and exits successfully without a compute result. On a later version the same error fails the smoke. A successful submission follows the ordinary result check.
