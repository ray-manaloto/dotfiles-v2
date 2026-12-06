# GCE Arm burst builds

Use the C4A on-demand arm64 VM for a short build or CPU test. The launch checks the billing account and the project's USD 30 alert before requesting one `c4a-standard-1`. Google enforces deletion after one hour of running time and auto-deletes the boot disk. Export results before expiry. A billing alert sends notifications and spending can exceed its threshold. Verify that the developer credit has been redeemed, is unexpired, and covers the selected SKU. The design uses standard provisioning because the benefit excludes Spot. [Developer benefits](https://developers.google.com/profile/help/benefits) · [Instance lifetime](https://cloud.google.com/compute/docs/instances/limit-vm-runtime)

## Architecture & `$0.00/mo` Idle Egress

The burst network uses dedicated private infrastructure rather than exposing instances on the public internet:

- **Custom-mode VPC & Subnet:** `offload-vpc` (`offload-us-central1`, `10.128.0.0/20`) with Private Google Access (`--enable-private-ip-google-access`).
- **IAP-only Ingress:** `offload-allow-iap-ssh` admits TCP port 22 only from Cloud IAP (`35.235.240.0/20`) to tagged instances (`offload-burst`).
- **Zero Public VM IPs & Keyless Guest:** `offload-c4a` launches with `--no-address --no-service-account --no-scopes`.
- **Zero-Idle Public Cloud NAT:** `offload-router` + `offload-nat` (`--auto-allocate-nat-external-ips --nat-custom-subnet-ip-ranges=offload-us-central1`) provide outbound HTTPS (`apt`, Tailscale) while instances run, and Public NAT gateway + external IP charges drop to `$0.00/hr` when 0 VMs are assigned (verify with `gcloud compute routers get-nat-ip-info offload-router --region=us-central1 --project="$OFFLOAD_GCE_PROJECT" --format=json`).

## Commands

Set `OFFLOAD_GCE_PROJECT`, `OFFLOAD_BILLING_ACCOUNT`, `OFFLOAD_BUDGET_ID`, and `OFFLOAD_GCE_ZONE` (optional overrides: `OFFLOAD_GCE_REGION`, `OFFLOAD_GCE_IMAGE`, `OFFLOAD_GCE_IMAGE_PROJECT`, `OFFLOAD_GCE_NETWORK`, `OFFLOAD_GCE_SUBNET`, `OFFLOAD_GCE_ROUTER`, `OFFLOAD_GCE_NAT`, `OFFLOAD_GCE_FIREWALL`, `OFFLOAD_GCE_SUBNET_RANGE`; when `OFFLOAD_GCE_REGION` is set alongside `OFFLOAD_GCE_ZONE`, both must belong to the same region). Select a C4A-capable zone (e.g., `us-central1-a`).

```sh
mise run offload:gcp:auth
mise run offload:gcp:identity
mise run offload:gcp:network
mise run offload:gcp:create
mise run offload:gcp:smoke
```

The `auth` task obtains owner Google CLI and local Application Default Credentials (`openid`, `cloud-platform`, `userinfo.email`, `colaboratory`) and binds ADC quota to `$OFFLOAD_GCE_PROJECT`. The `identity` task enables required APIs (including `compute`, `iap`, `billingbudgets`, `iamcredentials`, and `colaboratory.googleapis.com`), creates `offload-burst`, grants owner token creation, and binds `roles/compute.instanceAdmin.v1` and `roles/iap.tunnelResourceAccessor` without creating service-account JSON keys. The `network` task idempotently creates or verifies `offload-vpc`, `offload-us-central1`, IAP SSH firewall, and Cloud Router/NAT. It fails closed without changing anything when a same-named resource differs from what it would create:

- a subnet or router on another VPC;
- a firewall rule that is disabled or has any source, target, port or selector beyond IAP `35.235.240.0/20` to tag `offload-burst` on tcp:22;
- a NAT that is not `AUTO_ONLY`, holds reserved IPs, or does not cover the subnet's primary range.

The `create` task runs the IAP SSH tailnet join with `CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT=offload-burst@...`. `--impersonate-service-account` alone does not reach the inner `gcloud compute start-iap-tunnel` ProxyCommand, and only the service account holds `roles/iap.tunnelResourceAccessor`.

After merge, apply the repository tailnet policy with `mise run tailnet:policy --apply` (check first with `mise run tailnet:policy --check`). `offload:gcp:create` waits for bootstrap over `--tunnel-through-iap`, mints an ephemeral single-use `tag:offload` key locally, and delivers it via SSH stdin.

Before running `offload:gcp:smoke`, obtain the Tailscale SSH host public key for `offload-c4a` through an authenticated tailnet channel and register it in `~/.ssh/known_hosts` as `offload-c4a <key-type> <public-key>`; the smoke enforces `StrictHostKeyChecking=yes`.
