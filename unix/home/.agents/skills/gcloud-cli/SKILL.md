---
name: gcloud-cli
description: >-
  Use when managing Google Cloud resources (`gcloud`, `bq`, `gcloud storage`),
  opening IAM-authenticated `cloud-sql-proxy` tunnels, or deploying with
  `firebase` CLI using keyless impersonation and budget-first checks.
metadata:
  upstream-kind: original
---

# Google Cloud, Cloud SQL Proxy & Firebase CLIs

Cross-harness guide for the `mise`-pinned Google infrastructure CLIs (`gcloud` via `vfox:jdx/vfox-gcloud`, `cloud-sql-proxy`, `firebase`) instead of stdio `gcloud-mcp` or preview `cloudcli`.

## Safety & Flag Discovery Rules

- **Upstream `gcloud` validation rules:** Follow the upstream `gcloud` skill in `google/skills` (`skills/cloud/gcloud/SKILL.md`; plugin copy at `plugins/cloud/google-cloud-developer/skills/gcloud/SKILL.md`) for leaf-level syntax validation — run `gcloud help <leaf_command>` before proposing flags — and for its data-reduction rules; this skill does not restate them. Inspect `firebase <cmd> --help` and `cloud-sql-proxy --help` the same way for those CLIs.
- **Explicit scope where supported:** Pass `--project="$PROJECT"` for project-scoped commands, pass `--region` for regional resources or `--zone` for zonal resources (omit location flags on global commands such as `gcloud projects describe`), pass `--quiet` for non-interactive runs, and bound list output with `--limit`, `--filter`, or `--format=json` so context stays small.
- **Keyless identity only (never create SA JSON keys):** Authenticate with `gcloud auth login` + ADC (`mise run offload:gcp:auth`) and act via `--impersonate-service-account=offload-burst@<project>.iam.gserviceaccount.com`.
- **Budget & network invariants for `dotfiles-v2-burst`:**
  - Verify active billing and the project-scoped USD 30/month budget with alert thresholds before launching any GCE VM (`mise run offload:gcp:create` enforces this in code).
  - Use custom VPC `offload-vpc` + subnet `offload-us-central1` + IAP-only SSH (`35.235.240.0/20` TCP:22) + Public Cloud NAT `--auto-allocate-nat-external-ips` (`$0.00/mo` at 0 VMs).
  - Never create VMs with public IPs (`--no-address`) or default service accounts (`--no-service-account --no-scopes`); always pair `--max-run-duration=1h` with `--instance-termination-action=DELETE`.
  - Verify Cloud NAT idle state with `gcloud compute routers get-nat-ip-info offload-router --region=us-central1 --project=dotfiles-v2-burst --format=json` (`result` empty when 0 VMs exist).

## Companion Tools

- **`cloud-sql-proxy`:** Connect locally over IAM-authenticated tunnels (`cloud-sql-proxy INSTANCE_CONNECTION_NAME`) without opening Cloud SQL public authorized networks.
- **`firebase`:** Aliased to `npm:firebase-tools` under `[tool_alias]` so all three platforms (`macos-arm64`, `linux-x64`, `linux-arm64`) run natively via locked Node; pair inside Antigravity with the `firebase` skills plugin (`reviewer-plugins.json`).
- **Antigravity IDE note:** In `agy`, the `google-cloud-developer` plugin provides Google's dynamic skill discovery (`finding-google-skills`) and `developer-knowledge` MCP (`google_credentials` auth).
