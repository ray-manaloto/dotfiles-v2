---
name: colab-operator
description: >-
  Use when creating or managing Google Colab CPU/GPU/TPU runtimes, running
  one-off scripts, syncing files, or configuring Colab ADC auth via the
  mise-pinned `colab` CLI instead of `colab-mcp`.
---

# Colab Session Operator (`colab` CLI)

Operate Google Colab runtimes with the `mise`-pinned `colab` CLI (`pypi:google-colab-cli`) and `dotfiles-v2` Application Default Credentials (`--auth adc`).

## Authentication

- Always prefer `--auth adc` before the subcommand so agents run non-interactively without keyring/browser OAuth prompts:

```sh
colab --auth adc --config /tmp/colab-sessions.json sessions
```

- Colab backends require four scopes plus quota project setup (automated by `mise run offload:gcp:auth` and `mise run offload:gcp:identity`):

```sh
gcloud auth application-default login \
  --scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory
gcloud auth application-default set-quota-project "$OFFLOAD_GCE_PROJECT"
```

- Check active identity/scopes in one call with `colab --auth adc whoami` or `colab --auth adc sessions`. Never confuse CLI ADC auth with in-VM `colab auth`.

## Workflow

- **One-shot offload (preferred):** `colab run` creates an isolated runtime, executes a script, and stops it cleanly even on failure:

```sh
colab --auth adc --config /tmp/colab-sessions.json run script.py
```

- **Persistent session lifecycle:** Always name sessions (`-s <name>`) and tear down when finished (`colab --auth adc stop -s <name>`) so compute units (CUs) do not leak. Default working directory on the runtime is `/content`.
- **Isolate local state:** Always pass `--config <scratch-path>` for automated or parallel runs instead of mutating `~/.config/colab-cli/sessions.json`.
- **Non-interactive rule:** Never run interactive `colab repl`, bare `colab ssh`, `colab auth`, or `colab drivemount` from unattended agent scripts.

## Known Caveats & Guardrails

- **No reverse tunnels or proxies:** Never run unauthorized inbound network listeners or tunnel binaries (ssh/ngrok/frp) inside Colab VMs; abuse filters can flag the account.
- **`colab ssh` HTTP 403 (`googlecolab/google-colab-cli#320`):** Fresh runtimes may return HTTP 403 on `colab ssh`; use `colab exec`, `colab run`, `colab upload`, and `colab download` instead.
- **High-tier GPU 503 timeouts (`googlecolab/google-colab-cli#292`):** `colab new --gpu A100` or `H100` can hit 30s POST 503 timeouts via CLI even when web UI or `--gpu T4` / `--gpu L4` / CPU succeeds.
- **Public API transition (`googlecolab/google-colab-cli#289`):** Ensure `colaboratory.googleapis.com` is enabled on the ADC quota project (`dotfiles-v2-burst`).
- **Google AI Ultra:** Includes 2,000 CU/month, up to 24h background execution, and native Antigravity (`agy`) inside the Colab web UI.
