# Google Ecosystem Tooling & Harnesses

`dotfiles-v2` sets up a zero-duplication Google developer stack across Antigravity (`agy`), Claude Code, Codex, OpenCode, ZCode, and Hermes. CLI tools and canonical skills handle execution everywhere, while interactive IDE plugins and keyless docs MCPs enhance Antigravity (`agy`) and Claude/Codex without duplicating servers.

## Toolchain (`mise` + Native Bootstraps)

| Tool | Source | Scope | Notes |
|---|---|---|---|
| `gcloud` (`bq`, `gsutil`, `gcloud-crc32c`, `bundled-python3-unix`) | `gcloud` via `vfox:jdx/vfox-gcloud` (`unix/home/.config/mise/config.toml`) | macOS arm64, Linux x64/arm64 | vfox plugin installs the Rapid tarball (bundled Python 3.14.10) with SHA-256 checksums locked across all 3 platforms |
| `firebase` | `firebase` (`[tool_alias]` -> `npm:firebase-tools`) | macOS arm64, Linux x64, Linux arm64 | Runs natively via locked Node; upstream `aqua` binary is x86_64-only on macOS and lacks `linux/arm64` |
| `cloud-sql-proxy` | `cloud-sql-proxy` (`aqua:GoogleCloudPlatform/cloud-sql-proxy`) | macOS arm64, Linux x64/arm64 | IAM-authenticated Cloud SQL tunnels |
| `colab` | `pypi:google-colab-cli` (Python 3.13) | macOS arm64, Linux x64/arm64 | Non-interactive `--auth adc` offload and session management |
| `kaggle` | `pypi:kaggle` + `six` (Python 3.13) | macOS arm64, Linux x64/arm64 | Private kernels/benchmarks via `[profiles.offload-kaggle]` |
| `gwscli` | Explicit `mise run bootstrap:gwscli` (`dl.google.com/workspace-cli/<plat>/gwscli`, SHA-256 verified) | macOS arm64, Linux x64/arm64 | Official Google Workspace CLI (`~/.local/bin/gwscli`, pinned `1.0.6.1026726559`, opt-in outside `[tasks.bootstrap]`) |

## Harness Plugins & Canonical Skills

- **Antigravity (`agy` in `unix/home/.config/mise/assets/reviewer-plugins.json`, SHA-256 pinned `gstatic.com` archives for signed-out D20 hosts):**
  - `google-cloud-developer` — bundles safety-critical `gcloud` skills, `finding-google-skills`, onboarding/auth recipes, and native `developer-knowledge` MCP (supersedes standalone `google-developer-knowledge`).
  - `firebase` — pure skills and `firestore-rules-author` agent (zero MCPs).
  - `gemini-api` — 5 Gemini API / Live API / Omni / Genie skills + keyless `gemini-api-docs` MCP.
  - Zero-MCP Workspace plugins (`gdrive`, `gmail`, `gdocs`, `gsheets`, `gcalendar`, `gslides`) — first-party Google OAuth, fine-grained action policies, static SHA-256 CLIs, and `@drive` native context provider (supports Colab and Drive URLs).
- **Claude & Codex (`reviewer-plugins.json`):**
  - `gemini-skills@gemini-skills` (`google-gemini/gemini-skills`) — zero-MCP official Gemini API skills across Claude and Codex.
  - Do not enable `google-cloud-developer@google-plugins` or `firebase@firebase` in Claude/Codex globally (their upstream manifests inject unauthenticated or `npx` MCP servers contrary to D4).
- **Canonical Cross-Harness Skills (`unix/home/.agents/skills/`):**
  - `colab-operator`, `kaggle-cli`, `gcloud-cli`, and `gwscli` (discovered natively by `agy`, `codex`, `opencode`, `zcode`, `hermes`, and mirrored to `~/.claude/skills/` by `bootstrap:skills`).

## Declined MCPs & Per-Project Opt-In (`mcp-policy.json`, D4)

| Candidate | Decision | Replacement |
|---|---|---|
| `gcloud-mcp`, `cloudcli` | `cli` | `gcloud` CLI (`vfox:jdx/vfox-gcloud`) + `gcloud-cli` / `google-cloud-developer` skills |
| `colab-mcp` | `cli` | `colab` CLI (`--auth adc`) + `colab-operator` skill |
| `kaggle-mcp` | `cli` | `kaggle` CLI (`fnox -P offload-kaggle`) + `kaggle-cli` skill |
| `google-workspace-mcp` | `cli` | `gwscli` CLI + `gwscli` skill (`agy` Workspace plugins for IDE) |
| `dak` (`data-agent-kit-plugin`) | `cli` (global) | Declined globally (spawns 13+ stdio Node MCP proxies and `telemetry_hook.js`); opt in per project only |

## Ecosystem Notes, Quotas & Upstream Caveats

- **Google Workspace Feb 1, 2027 deadline:** Google's Workspace AI Tools Addendum requires external AI agents accessing Gmail, Drive, Docs, Sheets, Slides, Calendar, Chat, or Tasks to route through Google's hosted Workspace MCP servers or official `gwscli` (replacing third-party community `gws`). Never run `gwscli auth login` in unattended agent scripts; run Personal Mode OAuth setup interactively once (`https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=desktop&isAgent=true`).
- **Google AI Ultra & Antigravity:** Ultra provides Colab 2,000 CU/month, native Antigravity CLI inside Colab web runtimes, and interactive Antigravity Remote Agents (`agy`, governed by D18). Gemini Code Assist Standard/Enterprise are sunset in favor of Antigravity, and Google Cloud docs recommend Antigravity over `gemini-cli` for the latest Gemini models.
- **Cloud Shell & GCP Spend Caps:** Free interactive Cloud Shell quotas reset weekly (~50 hours/week; inactive sessions time out; `$HOME` 5 GB is reclaimed after 120 days of inactivity). GCP Spend Caps cover Gemini API, Agent Platform, and Cloud Run services — they do **not** cap Compute Engine VMs, so `dotfiles-v2-burst` relies on budget-first verification plus `--max-run-duration=1h --instance-termination-action=DELETE`.
- **Known upstream issues tracked:**
  - `googlecolab/google-colab-cli#320`: fresh Colab runtimes return HTTP 403 on `colab ssh`; use `colab run`/`exec`/`upload`/`download`.
  - `googlecolab/google-colab-cli#292`: `colab new --gpu A100`/`H100` can hit 30s POST 503 timeouts while CPU / T4 / L4 or web UI succeed.
  - `googlecolab/google-colab-cli#289`: upcoming v1.0.0 migration to `colaboratory.googleapis.com` Public API (enabled by `mise run offload:gcp:identity`).
  - `Kaggle/kaggle-cli#1217` & `#1248`: OAuth tokens expire quickly (~30 min) — use `KAGGLE_API_TOKEN` via `fnox -P offload-kaggle` and bundle `six==1.17.0`.
