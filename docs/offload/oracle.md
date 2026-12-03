# Oracle A1 Arm jobs

Use a single Ampere A1 for small arm64 builds and low-concurrency Python jobs. Create in the home region with an Always Free eligible image and verify remaining compute and boot-volume quota. The task requests 2 OCPUs, 12 GB memory and a 50 GB boot volume. Oracle's monthly free allowance is 1,500 OCPU-hours and 9,000 GB-hours. Oracle can reclaim a VM when seven days of usage meet all three idle criteria: 95th-percentile CPU below 20%, network below 20% and A1 memory below 20%. Keep durable results elsewhere. [Always Free limits and reclamation](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)

Select OFFLOAD_OCI_COMPARTMENT, OFFLOAD_OCI_AD, OFFLOAD_OCI_SUBNET and OFFLOAD_OCI_IMAGE. Use a dedicated quota-limited compartment, private subnet with outbound connectivity, and an Always Free eligible Ubuntu 24.04 arm64 image with Python, curl, apt and systemd. The bootstrap authenticates the Tailscale apt repository, enables tailscaled and creates the unprivileged dev account. Configure OCI_CLI_REGION, OCI_CLI_TENANCY, OCI_CLI_USER and OCI_CLI_FINGERPRINT for the matching least-privileged API signing key. Generate the API signing pair once with `mise run offload:oracle:keys`. The private PEM goes to OCI_CLI_KEY_CONTENT via secret:set. Register its public half in the dedicated user's OCI API keys. Set OFFLOAD_OCI_SSH_PUBLIC_KEY to the authorized SSH public key file and OFFLOAD_OCI_BASTION to the submitting host's configured SSH jump host. Verify SSH host keys through a trusted channel. The instance needs private connectivity from the bastion.

Before running the smoke, obtain the Tailscale SSH host public key for the new node through an authenticated tailnet channel. Register the verified key in the submitting user's `~/.ssh/known_hosts` as `offload-a1 <key-type> <public-key>`. The smoke requires an exact host-key match. The bootstrap connection through the bastion uses the instance's ordinary SSH key under its private IP address.

```sh
mise run offload:oracle:create
mise run offload:oracle:smoke
```

Creation retries explicit host-capacity failures up to five times, one minute apart. Inspect the compartment after an ambiguous response and before another launch. After merge, apply the repository tailnet policy with `mise run tailnet:policy --apply`. The launch waits for bootstrap, mints an ephemeral single-use tag:offload key and sends it through SSH stdin. Use the smoke's counter report to decide whether hardware benchmarks can run there.
