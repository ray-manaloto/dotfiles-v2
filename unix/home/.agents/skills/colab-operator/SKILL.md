---
name: colab-operator
description: >-
  Use when creating or managing Google Colab CPU/GPU/TPU runtimes, running
  one-off scripts, syncing files, or configuring Colab ADC auth via the
  mise-pinned `colab` CLI instead of `colab-mcp`.
metadata:
  upstream-kind: original
  upstream-note: Name collides with an unrelated third-party skill; this skill is original dotfiles-v2 content.
---

# Colab Session Operator (`colab` CLI)

Operate Google Colab runtimes with the `mise`-pinned `colab` CLI (`pypi:google-colab-cli`) and `dotfiles-v2` Application Default Credentials (`--auth adc`).

## Authentication

- Always prefer `--auth adc` before the subcommand so agents run non-interactively without keyring/browser OAuth prompts:

```sh
colab --auth adc usage
```

- Colab backends require four scopes plus quota project setup (automated by `mise run offload:gcp:auth` and `mise run offload:gcp:identity`):

```sh
gcloud auth application-default login \
  --scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory
gcloud auth application-default set-quota-project "$OFFLOAD_GCE_PROJECT"
```

- Check active identity, scopes, and compute-unit balance with `colab --auth adc usage`, or inspect an isolated session file with `colab --auth adc --config "$cfg" sessions`. Never confuse CLI ADC auth with in-VM `colab auth`.

## Workflow

- **One-shot offload (preferred):** Create a private scratch directory per workflow and pass `--config "$dir/sessions.json"` to `colab run` with a named session and `--keep`, then stop it explicitly. `colab run`'s own teardown swallows `unassign` errors and can exit zero while the runtime stays allocated; `colab stop` exits non-zero when `unassign` fails. It also exits 0 on "not found" without unassigning, so treat only its `[colab] Session terminated.` line as proof of teardown. Remove `"$dir"` only after that line appears, and fail otherwise:

```sh
dir="$(mktemp -d)"
cfg="$dir/sessions.json"
name="run-$(date +%s)"
# Capture the status in a conditional so `set -e` callers still reach the stop below.
rc=0
colab --auth adc --config "$cfg" run -s "$name" --keep script.py || rc=$?
# `stop` also exits 0 on "not found", so require its confirmation line.
if colab --auth adc --config "$cfg" stop -s "$name" | grep -qF '[colab] Session terminated.'; then
  rm -rf -- "$dir"
else
  echo "Stop unconfirmed; retry: colab --auth adc --config \"$cfg\" stop -s \"$name\"" >&2
  rc=1
fi
exit "$rc"
```

- **Persistent session lifecycle:** Create one private scratch directory per workflow, pass `--config "$cfg"` on every lifecycle command (`new`, `exec`, `sessions`, `stop`), name sessions (`-s SESSION_NAME`), and remove `"$dir"` only after `stop` succeeds so compute units (CUs) do not leak. Default working directory on the runtime is `/content`:

```sh
dir="$(mktemp -d)"
cfg="$dir/sessions.json"
colab --auth adc --config "$cfg" new -s SESSION_NAME
colab --auth adc --config "$cfg" exec -s SESSION_NAME -f script.py
colab --auth adc --config "$cfg" stop -s SESSION_NAME && rm -rf -- "$dir"
```

- **Isolate local state:** Never share a fixed `/tmp/colab-sessions.json` path across parallel runs or mutate `~/.config/colab-cli/sessions.json`; keep a per-workflow `mktemp -d` directory and pass its `--config "$cfg"` to every command until teardown succeeds.
- **Non-interactive rule:** Never run interactive `colab repl`, bare `colab ssh`, `colab auth`, or `colab drivemount` from unattended agent scripts.

## Known Caveats & Guardrails

- **No reverse tunnels or proxies:** Never run unauthorized inbound network listeners or tunnel binaries (ssh/ngrok/frp) inside Colab VMs; abuse filters can flag the account.
- **`colab ssh` HTTP 403 (`googlecolab/google-colab-cli#320`):** Fresh runtimes may return HTTP 403 on `colab ssh`; use `colab exec`, `colab run`, `colab upload`, and `colab download` instead.
- **High-tier GPU 503 timeouts (`googlecolab/google-colab-cli#292`):** `colab new --gpu A100` or `H100` can hit 30s POST 503 timeouts via CLI even when web UI or `--gpu T4` / `--gpu L4` / CPU succeeds.
- **Public API transition (`googlecolab/google-colab-cli#289`):** Ensure `colaboratory.googleapis.com` is enabled on the ADC quota project (`dotfiles-v2-burst`).
- **Google AI Ultra:** Includes 2,000 CU/month, up to 24h background execution, and native Antigravity (`agy`) inside the Colab web UI.
