---
name: kaggle-cli
description: >-
  Use when running Kaggle kernels, checking weekly accelerator quotas,
  downloading datasets, or running benchmarks via the mise-pinned `kaggle` CLI
  under scoped `fnox` profile `offload-kaggle` instead of remote `kaggle-mcp`.
metadata:
  upstream-kind: original
---

# Kaggle CLI (`kaggle`)

Use the `mise`-pinned `kaggle` CLI (`pypi:kaggle`, bundled with `six`) through the scoped `offload-kaggle` `fnox` profile for headless kernel execution, datasets, models, competitions, and quota checks instead of remote `kaggle-mcp`.

## Authentication & Secret Hygiene

- Store `KAGGLE_API_TOKEN` in Doppler/fnox under `[profiles.offload-kaggle]` in the shared fnox configuration. Never write raw tokens into `~/.kaggle/access_token`, `~/.kaggle/kaggle.json`, or MCP configs.
- Run Kaggle offload commands via the mise task (`mise run offload:kaggle:smoke`). Keep direct `fnox ... exec` out of interactive agent shells (`dcg` and Codex guards deny `fnox exec` outside approved task or daemon boundaries).
- **Token preference (`Kaggle/kaggle-cli#1217`):** Prefer `KAGGLE_API_TOKEN` over `kaggle auth login` OAuth for automated workflows; short-lived OAuth access tokens expire quickly (~30 min) and fail unattended polling.
- **Account gate:** Kaggle accounts require one-time phone verification (`kaggle.com/settings` -> Account -> Phone verify) before GPU accelerators or `enable_internet: true` kernels are allowed. CPU private offline kernels work before verification.

## Offload Kernel Workflow

1. Create a temporary directory with `job.py` and `kernel-metadata.json`:
   - Set `"is_private": true`, `"kernel_type": "script"`, `"language": "python"`.
   - Default to `"enable_gpu": false` and `"enable_internet": false` unless specifically approved and phone-verified.
2. Push, poll, and collect outputs cleanly:

```sh
kaggle kernels push -p "$workdir"
kaggle kernels status "${KAGGLE_USERNAME}/${slug}"
kaggle kernels output "${KAGGLE_USERNAME}/${slug}" -p "$workdir"
```

3. Use `kaggle <group> --help` (for example `kaggle quota`, `kaggle kernels --help`, `kaggle benchmarks --help`) to confirm installed CLI flags rather than guessing from memory.
