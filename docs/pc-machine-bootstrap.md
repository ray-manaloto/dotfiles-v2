# PC machine bootstrap

The November 25, 2026 Option A cutover moved pc's machine bootstrap to
dotfiles-v2. The canonical declaration is
[`config.pc.toml`](../unix/home/.config/mise/config.pc.toml) in the
`linux,pc` environment. The former cpp-standard `mise.pc.toml` is retired
as a source of host configuration. cpp-standard was sunset on November 27,
2026, and nothing on pc is maintained from it. Its compiler-runner files on
pc (`/etc/gha-runner/cpp-compiler` and the `cpp-standard-amd64` runner
group) are legacy: do not extend them. This repository is the source of
truth for the runner launcher (guest secrets: `docs/secrets.md`).

Run `mise run pc:doctor` to check bootstrap drift, live kernel settings,
the Docker `--privileged` flag (only the D46 development guests may use it), CDI, pending updates, and runner firewall. The
apt-cache exception is a UFW forward rule under `ufw-user-forward`.
The pinned mise firewall backend supports host input and output rules.
Keep the existing forward exception in UFW and use the doctor to verify it.

Before changing the runner firewall or launcher, let the guarded `pc:apply-system` task
check that jobs are idle, stop the active runner slots, apply the reviewed
file changes, and restore the slots it stopped. Leave services running for
the task to inventory unless you intend to retire them. Recheck the fence after applying.

Job slots share the bridge `br-gha`. The `DOCKER-USER` rules keep them apart only while the kernel module
`br_netfilter` is loaded and `net.bridge.bridge-nf-call-iptables` is 1; otherwise iptables never sees traffic
between two containers on one bridge (#1625). `/etc/modules-load.d/br_netfilter.conf` loads the module at boot, and
`/etc/sysctl.d/90-dotfiles-dev.conf` sets the value after it, both before Docker and the slots start. The doctor row
`kernel-watch` is red when the value isn't 1 or is missing (module not loaded), the `bootstrap` rows are red when a
file is missing, and `gha-slot` starts no job or warm container unless the value is 1. The IPv6 twin
`bridge-nf-call-ip6tables` isn't declared: the job network has no IPv6, and `gha-slot` refuses one that has.

A slot stop signals only its `gha-slot run` loop (`KillMode=mixed`). The round deregisters
its JIT runner first, waits up to `GHA_SLOT_DRAIN_SECONDS` (digits only, capped at 330; default 300) for a
running job, then removes its container. When the drain expires it stops the container first and only then
retries the deregistration, because GitHub answers 422 while the job container is alive. Each container carries
`gha-slot.owner-pid`, `gha-slot.owner-start` and `gha-slot.boot-id` labels. The `runner-orphans` doctor check
fails on any `pc-x86-*` container whose owner process (same boot, same start time, and the container's slot)
is not alive; a reused PID does not pass. Containers that predate the labels are matched by start order.
Remove one by hand only after its runner is idle and unregistered.
The declarations leave service restarts explicit. NVIDIA supplies
its refresh units with the toolkit package. Its settled CDI specification
lives under `/run/cdi`, and [`nvidia-cdi-refresh.env`](../unix/home/.config/mise/assets/pc/nvidia-cdi-refresh.env)
sets `NVIDIA_CTK_CDI_GENERATE_DISABLED_HOOKS=disable-device-node-modification` at
`/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env` so `nvidia-cdi-hook` does not
bind-mount `/nvct-params` over `/proc/driver/nvidia/params` (Linux denies `mount proc` in
unprivileged user+PID namespaces—breaking `unshare --mount-proc` and `agy` terminal
sandboxes—when `/proc` carries an overmount; `pc` has one GPU and D46 guests are
host-equivalent). Rollout sequence after merging a change to this file:

1. Advance the remote checkout first (`pc:apply-system` reads the remote checkout and does not update it): `mise run pc:sync`.
2. Deploy `/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env`: `mise run pc:apply-system --apply --allow-runner-change`.
3. Regenerate `/run/cdi/nvidia.yaml` and verify the host: `ssh pc 'sudo systemctl start nvidia-cdi-refresh.service' && mise run pc:doctor`.
4. Recreate any already-created `--cuda` containers (`dotfiles-v2`), because Docker executes CDI hooks only when building the container OCI spec (first drain/close live sessions): `ssh pc 'docker rm -f dotfiles-v2' && mise run container:up --target pc --cuda`, then verify with `mise run cpp:cert --target pc --container dotfiles-v2 --only V2`.

## Dedicated toolchains runner

Dotfiles-v2 CI stays on GitHub-hosted runners. The pc runner is reserved for
the `ray-manaloto/toolchains` repository's compiler build workflow. Its slot is
`toolchains`, its repository ID is `1479802645`, and its dedicated runner group
is `toolchains-ci`. The GitHub App cannot register repository-scoped runners;
the slot uses organization-scope JIT registration with the dedicated group ID.
That group must select only repository ID `1479802645` and only the main-branch
build workflow.

The launcher issues a single-use JIT registration after checking the selected
repository and runner-group policy. The runner-side job-start hook admits only
`workflow_dispatch` on `refs/heads/main` from
`ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main`. Workflow
YAML filters are not the admission boundary. The hook checks event, repository,
ref and workflow identity before checkout. Each registered runner handles one
job and is removed afterward. The job container has no Docker socket or sudo, <!-- env-policy: ok the job container is isolated by design, a mechanism -->
uses the `ghajobs.slice` resource budget, and runs behind the isolated jobs
network.

Keep ordinary toolchains builds on GitHub-hosted runners through qualification
and promotion. The downstream `build.yml` must provide an explicit manual
qualification opt-in, for example a `workflow_dispatch` boolean input
`qualify_pc_runner` defaulting to `false`. Only that opt-in path may request
the dedicated runner, using both group `toolchains-ci` and label
`toolchains-build-v1`; a normal dispatch must continue to use hosted runners.
The opt-in path must run the same build job so the positive canary exercises
the real job. Do not promote normal workflow routing until both scheduler
canaries pass and the owner approves a separate reviewed workflow change.

Owner rollout sequence:

1. Keep dotfiles-v2 workflows on hosted runners. Confirm the toolchains build
   workflow is merged and its `workflow_dispatch` path is available on `main`.
   The current workflow ref must be exactly
   `ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main`; stop
   here until the file exists on the live repository's main branch.

2. Create or reconcile the GitHub organization runner group. These commands
   require an owner credential with organization runner-group administration.
   First inspect existing groups so a repeated rollout does not create a
   duplicate:

   ```sh
   gh api --paginate orgs/ray-manaloto/actions/runner-groups --jq \
     '.runner_groups[] | {id,name,default,visibility}'
   ```

   For a new group, create it with public-repository and workflow policies
   already set, then capture the returned numeric ID:

   ```sh
   GROUP_ID=$(gh api --method POST orgs/ray-manaloto/actions/runner-groups \
     -f name=toolchains-ci \
     -f visibility=selected \
     -F 'selected_repository_ids[]=1479802645' \
     -F allows_public_repositories=true \
     -F restricted_to_workflows=true \
     -f 'selected_workflows[]=ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main' \
     --jq .id) || exit 1
   printf 'toolchains-ci runner group ID: %s\n' "$GROUP_ID"
   ```

   If `toolchains-ci` already exists, do not create a duplicate. Obtain its ID
   from the organization runner-group list, confirm it is not the `Default`
   group (ID `1`), then reconcile its policy and complete repository selection:

   ```sh
   GROUP_ID=$(gh api --paginate orgs/ray-manaloto/actions/runner-groups \
     --jq '.runner_groups[] | select(.name == "toolchains-ci") | .id') || exit 1
   case "$GROUP_ID" in
     ''|1|*[!0-9]*) printf 'expected exactly one non-Default toolchains-ci group ID\n' >&2; exit 1 ;;
   esac
   gh api --method PATCH "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID" \
     -f name=toolchains-ci \
     -f visibility=selected \
     -F allows_public_repositories=true \
     -F restricted_to_workflows=true \
     -f 'selected_workflows[]=ray-manaloto/toolchains/.github/workflows/build.yml@refs/heads/main' || exit 1
   gh api --method PUT "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/repositories" \
     -F 'selected_repository_ids[]=1479802645' || exit 1
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID" --jq \
     '{id,name,default,visibility,allows_public_repositories,restricted_to_workflows,selected_workflows}'
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/repositories" --jq \
     '{total_count,repositories:[.repositories[]|{id,full_name}]}'
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/runners" --jq \
     '{total_count,runners:[.runners[]|{id,name,status,busy,labels}]}'
   ```

   Verify `default` is `false`, `visibility` is `selected`, public
   repositories are allowed, workflow restriction is enabled with exactly the
   one workflow ref above, and the repository response has `total_count: 1`
   with ID `1479802645`. Use this exact group ID in the slot command below.
   Before the first JIT registration, require the runner endpoint to report
   `total_count: 0`. If it contains any runner, reconcile and remove every
   existing member before qualification; do not allow an unqualified member
   to share this group. Require the group to be empty immediately before each
   JIT registration and after each one-shot runner is removed. Before
   production routing, require the verified persistent service runner to be
   its sole member, online and idle.
   The launcher repeats these checks against GitHub immediately before JIT
   registration. The GitHub App needs organization runner registration and
   read access to both group-policy endpoints. Keep its credentials in the
   host-side App configuration and out of the job container. <!-- env-policy: ok the GitHub App is configured on the pc host, a mechanism -->

3. During a pc runner maintenance window, sync the reviewed launcher and
   firewall declarations. Before applying the new slice limit, project the
   existing active and enabled runner slots plus live container allocations
   against the intended 32 GiB cap using the synced candidate launcher:

   ```sh
   mise run pc:sync
   ssh pc 'sudo -n bash "$HOME/dev/dotfiles-v2/unix/home/.config/mise/assets/pc/gha-slot" budget-check --memory-cap 32g'
   ```

   This read-only preflight does not start the slice or change service state.
   Stop rollout if legacy reservations and live allocations exceed 32 GiB;
   resolve that capacity before installing the cap. Then preview and apply the
   reviewed runner-affecting changes through the guarded path:

   ```sh
   mise run pc:apply-system --allow-runner-change
   mise run pc:apply-system --apply --allow-runner-change
   ```

   `pc:apply-system` requires the synced remote checkout to be clean, on
   `main`, contained in `origin/main`, and the runner slots to be idle. It
   stops active slots for the apply and restores the slots it stopped. On pc,
   `ghajobs.slice` limits all slot containers together to 12 logical CPUs,
   32 GiB RAM and zero swap. The installed `budget-check` reads the live cgroup
   limit when the slice is active and the systemd `MemoryMax` when it is cold;
   it does not start the slice. Run `mise run pc:doctor` and retain the
   `runner-memory-budget` result after applying the cap, before qualification,
   and again before enabling. Its projection includes the stopped `toolchains`
   slot as well as other active or enabled slots.

   The production slot table is `unix/home/.config/mise/assets/pc/runner.json`.
   Edit it alongside the enabled services in `config.pc.toml`. Run
   `hk check --step pc-runner-config --all` before shipping and `mise run pc:doctor`
   after applying to see each slot's memory, CPU count and service state.
   The GitHub App private key stays on pc in `/etc/gha-runner/app.pem`.

   The hk step `pc-system-files` runs the vendor's checker on every declared pc system file
   (`systemd-analyze`, `iptables-restore`, `dockerd`, `smartd`, `sysctl`). A checker that is absent prints
   `NOT CHECKED` with the file name; the CI lint job has them all and fails instead. A unit that names a program or
   unit which only pc provides needs that name in `PC_PROGRAMS` or `PC_UNITS` in `tasks/py/pc_system_files.py`.

4. Reserve room for the candidate first. The four production slots currently use
   all 32 GiB. Qualification requires a reviewed capacity change before adding
   the disabled slot. Its temporary live configuration will show as drift in
   `pc:doctor`. Keep the candidate installed while fixing a failed probe or
   re-qualifying a disabled slot. Applying the production table removes the
   temporary slot.
   Add the disabled slot with the verified group ID. Run as the pc operator;
   the command contacts GitHub to reject a wrong group before atomically
   changing `/etc/gha-runner/runner.json`. It also dry-runs the candidate
   config. Inspect the resulting config and run the read-only dry-run:

   ```sh
   sudo /usr/local/sbin/gha-slot slot add toolchains \
     --name toolchains --scope org --group-id "$GROUP_ID" \
     --cpus 4 --memory 8g
   sudo /usr/local/sbin/gha-slot dry-run toolchains
   sudo systemctl is-enabled gha-slot@toolchains.service
   sudo systemctl is-active gha-slot@toolchains.service
   ```

   The last two commands must report disabled and inactive. Recheck the full
   projected budget with the candidate slot included before qualification:

   ```sh
   ssh pc 'sudo -n bash "$HOME/dev/dotfiles-v2/unix/home/.config/mise/assets/pc/gha-slot" budget-check --memory-cap 32g'
   ```

   Stop if the candidate reservation plus legacy reservations and live
   allocations exceed the 32 GiB cap. The installed launcher preflight also
   checks the configured or live slice budget before requesting a JIT token.
   Manual qualification requires `gha-slot@toolchains.service` to be disabled
   and inactive. The one-shot path activates `ghajobs.slice` before creating
   job containers, verifies live CPU, memory, and swap limits, then rechecks
   the budget against live `memory.max` before requesting JIT registration.
   Qualification stops if the live limits do not match the reviewed budget.
   Do not register a runner until the exact group and workflow policy, budget,
   `toolchains-admit.sh` installation, and network/cgroup checks are all in
   place.

   Warm the trusted tool cache after provisioning and before qualification:

   ```sh
   sudo /usr/local/sbin/gha-slot warm toolchains
   ```

   Cache volumes older than `cache_max_age_days` (default 7) are removed
   between rounds. If the cache has expired, wipe the old volumes and warm the
   replacement before qualification; warming an expired volume alone does not
   reset its age marker:

   ```sh
   sudo /usr/local/sbin/gha-slot wipe toolchains
   sudo /usr/local/sbin/gha-slot warm toolchains
   ```

5. Before registration, verify the group runner inventory is empty. Keep the
   persistent service stopped and disabled. In one terminal start the
   one-shot; in a separate terminal use the explicit qualification opt-in to
   dispatch the same build job on `main`:

   ```sh
   mise run pc:qualify-once toolchains
   ```

   ```sh
   sudo systemctl is-active ghajobs.slice
   sudo -n /usr/local/sbin/gha-slot budget-check
   # Copy the exact JIT runner ID printed by pc:qualify-once.
   RUNNER_ID="123456789"
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/runners" \
     | jq --argjson id "$RUNNER_ID" '.runners[] | select(.id == $id) | {id,name,status,busy,labels}'
   gh workflow run build.yml --repo ray-manaloto/toolchains --ref main \
     -f qualify_pc_runner=true
   gh run list --repo ray-manaloto/toolchains --workflow build.yml \
     --branch main --event workflow_dispatch --limit 20 \
     --json databaseId,headBranch,headSha,createdAt,status,conclusion
   # Set POSITIVE_RUN_ID from this exact dispatch (head SHA and dispatch time).
   POSITIVE_RUN_ID="123456789"
   gh run watch "$POSITIVE_RUN_ID" --repo ray-manaloto/toolchains --exit-status
   gh api "repos/ray-manaloto/toolchains/actions/runs/$POSITIVE_RUN_ID/jobs" \
     --jq '.jobs[] | {id,name,run_id,run_attempt,status,conclusion,runner_id,runner_name,runner_group_name,labels}'
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/runners" --jq \
     '{total_count,runners:[.runners[]|{id,name,status,busy,labels}]}'
   ```

   Attribute qualification to the exact workflow run ID and attempt, build job
   ID, JIT runner ID/name, `runner_group_name=toolchains-ci`, and
   `toolchains-build-v1` label. Require the job conclusion to be `success`,
   verify the job-start hook admitted it, inspect cgroup and network evidence,
   and verify the runner-group inventory is empty after cleanup. A successful
   `pc:qualify-once` command alone does not prove that the build job passed or
   that cleanup succeeded.

6. Run the negative scheduler canary only when a non-main branch contains the
   same qualification opt-in and build job. Source review must confirm this
   exact job still requests group `toolchains-ci` and label
   `toolchains-build-v1`, and is neither skipped nor redirected to hosted CI.
   Start a fresh one-shot, capture its exact JIT runner ID, and confirm the
   runner is online and idle before dispatch. Then request qualification on
   the non-main ref:

   ```sh
   mise run pc:qualify-once toolchains
   ```

   ```sh
   sudo systemctl is-active ghajobs.slice
   sudo -n /usr/local/sbin/gha-slot budget-check
   # Copy the exact JIT runner ID printed by pc:qualify-once.
   RUNNER_ID="123456789"
   NON_MAIN_REF="existing-non-main-ref"
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/runners" \
     | jq --argjson id "$RUNNER_ID" '.runners[] | select(.id == $id) | {id,name,status,busy,labels}'
   gh workflow run build.yml --repo ray-manaloto/toolchains --ref "$NON_MAIN_REF" \
     -f qualify_pc_runner=true
   gh run list --repo ray-manaloto/toolchains --workflow build.yml \
     --branch "$NON_MAIN_REF" --event workflow_dispatch --limit 20 \
     --json databaseId,headBranch,headSha,createdAt,status,conclusion
   # Set NEGATIVE_RUN_ID from the exact dispatch row; do not select an unrelated latest run.
   NEGATIVE_RUN_ID="123456789"
   gh run view "$NEGATIVE_RUN_ID" --repo ray-manaloto/toolchains --json databaseId,headBranch,headSha,status,jobs
   gh api "repos/ray-manaloto/toolchains/actions/runs/$NEGATIVE_RUN_ID/jobs" \
     --jq '.jobs[] | {id,name,run_id,run_attempt,status,conclusion,runner_id,runner_name,runner_group_name,labels}'
   gh api "orgs/ray-manaloto/actions/runner-groups/$GROUP_ID/runners" \
     | jq --argjson id "$RUNNER_ID" '.runners[] | select(.id == $id) | {id,name,status,busy,labels}'
   gh run cancel "$NEGATIVE_RUN_ID" --repo ray-manaloto/toolchains
   gh run view "$NEGATIVE_RUN_ID" --repo ray-manaloto/toolchains --json databaseId,status,conclusion
   # Repeat the run view until completed/cancelled before dispatching the control.
   gh workflow run build.yml --repo ray-manaloto/toolchains --ref main \
     -f qualify_pc_runner=true
   gh run list --repo ray-manaloto/toolchains --workflow build.yml \
     --branch main --event workflow_dispatch --limit 20 \
     --json databaseId,headBranch,headSha,createdAt,status,conclusion
   # Set POSITIVE_CONTROL_RUN_ID from that exact main-ref dispatch row.
   POSITIVE_CONTROL_RUN_ID="123456789"
   gh run view "$POSITIVE_CONTROL_RUN_ID" --repo ray-manaloto/toolchains --json databaseId,headBranch,headSha,status,jobs
   gh api "repos/ray-manaloto/toolchains/actions/runs/$POSITIVE_CONTROL_RUN_ID/jobs" \
     --jq '.jobs[] | {id,name,run_id,run_attempt,status,conclusion,runner_id,runner_name,runner_group_name,labels}'
   ```

   Select each run by exact run ID, attempt, dispatch time, branch and head
   SHA; do not use an unqualified latest run. Capture the negative build job
   ID and verify it requested the same group and label as the positive job,
   is pending for a runner rather than skipped, and leaves the exact runner
   online with `busy: false`. Record any GitHub policy or eligibility message
   shown for that job. A generic pending status and an idle runner do not prove
   that the workflow-group policy withheld assignment; if GitHub exposes no
   policy-specific evidence, record scheduler enforcement as `UNVERIFIED` and
   keep production routing disabled. Cancel that exact negative run and poll
   its run status until it is terminal with `status=completed` and
   `conclusion=cancelled`; do not dispatch the control while it is cancelling
   or otherwise active. Then dispatch the positive main-branch control on the
   same one-shot runner. Require its
   exact job to succeed on that runner and verify the group inventory is empty
   after cleanup. If the negative job is skipped, redirected, or does not
   request the same selector, mark the canary `UNVERIFIED` and keep routing
   disabled. This tests GitHub's selected-workflow routing; hook refusals for
   wrong events, refs and workflow identity are covered by fixtures in
   `tests/test_pc_runner_admission.py`. Never send a deliberately invalid
   event to a production runner.

7. Keep normal workflow dispatches hosted until the owner accepts both canary
   records and confirms the group is empty after one-shot cleanup.
   The persistent toolchains service recreates empty volumes at cache expiry
   and starts its next round without warming them. With the service disabled
   and the group empty, run `sudo /usr/local/sbin/gha-slot wipe toolchains`
   and repeat step 5 without warming. Require this cold build to pass and
   verify that the group is empty again after cleanup.

   To promote, first merge a reviewed change setting the managed toolchains service in
   `config.pc.toml` to `state = "running"` and `enabled = true`. Apply it
   through the guarded path above while ordinary builds still use hosted CI.
   Verify that `gha-slot@toolchains.service` is enabled and active. Match the
   service's current JIT runner ID to the sole member of `toolchains-ci` and
   confirm it is online, idle, and carries `toolchains-build-v1`. Only then
   merge the separate workflow change routing ordinary builds to this group
   and label. Keep ordinary builds hosted if any readiness check fails.

   If a later toolchain change requires a cache refresh, first complete the
   rollback in step 8. That rollback restores hosted selectors for ordinary and
   qualification dispatches and leaves the persistent service stopped and
   disabled. Before requalification, merge a reviewed workflow change that
   restores **manual-only qualification routing**: ordinary builds remain
   hosted, while only the explicit `workflow_dispatch` with
   `qualify_pc_runner=true` on `main` selects `toolchains-ci` and
   `toolchains-build-v1`. Keep the persistent service disabled and the group
   empty before each one-shot registration. During the run, expect only that
   one-shot runner in the group; verify the group is empty again after cleanup.

   Refresh and requalify the cache in this order, using the one-shot procedure
   in step 5 for each run:

   1. Wipe the stale cache and warm its replacement with
      `sudo /usr/local/sbin/gha-slot wipe toolchains` followed by
      `sudo /usr/local/sbin/gha-slot warm toolchains`; require the warm-cache
      qualification to pass and the group to be empty after cleanup.
   2. Wipe the cache again and do not warm it; require the cold-cache
      qualification to pass and the group to be empty after cleanup.

   Keep ordinary builds hosted through both runs. Only after both pass, promote
   in the order above: apply and verify the persistent service first, confirming
   its sole group member is online and idle, then merge the separate workflow
   change that routes ordinary builds to this group. Keep ordinary builds hosted
   if either qualification or any readiness check fails.

8. To roll back, first restore the full previously reviewed hosted `runs-on`
   selector in every build routing path, removing both the dedicated runner
   group and label selectors. Verify ordinary and qualification dispatches
   target hosted runners, then wait for any active dedicated-runner job to
   finish. If a job cannot finish, cancel that exact run and verify it is no
   longer active. Removing only the label leaves the group selector able to
   target the dedicated group. Record the target unit state and
   runner-group membership. Then stop the target unit explicitly, including
   when it is disabled: `pc:apply-system` restores every slot that was active
   when its drain began, so an active target would otherwise be restarted even
   after the managed declaration changes. In a reviewed change merged to
   `origin/main`, set the `toolchains` declaration in
   `unix/home/.config/mise/config.pc.toml` to `state = "stopped"` and
   `enabled = false`. Then, from the main checkout, run:

   ```sh
   sudo systemctl stop gha-slot@toolchains.service
   mise run pc:sync
   mise run pc:apply-system --allow-runner-change
   mise run pc:apply-system --apply --allow-runner-change
   sudo systemctl is-active gha-slot@toolchains.service
   sudo systemctl is-enabled gha-slot@toolchains.service
   ```

   `pc:sync` fast-forwards the pc checkout to the merged declaration. Run the
   apply commands from that clean synced `main` checkout; the preview must
   show the stopped/disabled declaration before applying it. The final checks
   must report inactive and disabled. Confirm the dedicated group has no
   registered runner, and leave the workflow label removed. Do not start the
   target unit between the explicit stop and completion of the guarded apply.
   If another cache refresh or qualification is needed, first recheck that
   ordinary and qualification dispatches still target hosted runners. Then
   restore the manual-only route described in step 7 before starting a new
   one-shot: only `workflow_dispatch` with `qualify_pc_runner=true` on `main`
   may select `toolchains-ci` and `toolchains-build-v1`. Keep ordinary builds
   hosted until requalification and promotion finish.

The `pc:qualify-once` task shares the maintenance lock used by `pc:sync` and
`pc:apply-system`. Do not run direct registration commands during maintenance.
To rotate the workflow or admission policy, restore hosted routing and verify
no build path selects the dedicated group, wait for active jobs to finish,
then explicitly stop and disable the persistent service before manual
qualification. Publish and review the new workflow revision, install its
reviewed launcher and hook through the guarded apply, repeat the owner
qualification and both scheduler canaries, then re-enable routing only after
the owner accepts the results.

Image Build remains hosted. The runner slot has no Docker socket, and its
network fence blocks access to host daemons. Any disposable BuildKit backend
requires a separate qualification and resource-budget review.

## Removing scratch files

Run `mise run pc:trash '~/dev/tmp/<task>'` to soft-delete a scratch path on
pc. The task runs [`pc_trash.py`](../tasks/py/pc_trash.py) on the host. The
script moves the path into `~/.local/share/Trash/files/` with a timestamp
suffix and writes a matching `.trashinfo` file, so desktop trash tools can
restore it. It resolves `~/` and relative paths against the remote home.

It refuses:

- paths outside the remote home, `/tmp` and `/var/tmp`
- `/tmp` and `/var/tmp` themselves, and any path in them where the path or an
  entry beneath it belongs to another user, is a special file (socket, FIFO,
  device), or is a symlink whose target leaves `/tmp` and `/var/tmp`
- top-level entries of the home, such as `~/dev`
- `~/.ssh`, `~/.gnupg`, `~/.config/fnox`, `~/.config/mise` and `~/.config/dcg`
- `~/.local/bin`, `~/.local/share/mise` and the Trash
- `~/dev/dotfiles-v2`
- anything inside or containing those paths
- paths with control characters (newline, tab, DEL), checked before connecting

Besides `/`, `$HOME` and its top-level entries, only these paths and the
dotfiles-v2 checkout are protected.

A home path is moved by rename, so it is refused when it sits on a different
filesystem from `~/.local/share/Trash`, such as a bind mount or tmpfs.
Scratch under `/tmp` and `/var/tmp` (tmpfs on pc) goes into the same home Trash
with the same `.trashinfo`, as the failsafe the
[freedesktop Trash spec](https://specifications.freedesktop.org/trash/1.0/)
allows (section 2, trashing other partitions "into the home trash directory").
Across filesystems the script copies the tree (mode, times and extended attributes included), compares every entry and file
byte, and removes the source only after the copy matches; a failed copy leaves
the source in place. A per-volume `/tmp/.Trash-$uid` would vanish with the
tmpfs, so it is not used.

The script holds the target by directory file descriptors rather than by path. It
opens each component from the allowed root (`$HOME`, `/tmp` or `/var/tmp`) with
`O_DIRECTORY|O_NOFOLLOW` and does every stat, rename, read and unlink with `dir_fd=`
(`os.fwalk` for the copy and the verify, `os.scandir(fd)` for the removal). It records the device and inode of each
ancestor and of the target, and re-checks them immediately before the rename and
before it removes the source after a cross-device copy. If an ancestor or the
target was swapped in between, it aborts with `identity changed`. The by-name rename is
itself followed by a check that the arrival in the Trash is the pinned object; if not, it is
moved back; if that move back fails, the object stays in the Trash with its `.trashinfo` and
the error names it.
The rename never overwrites: on Linux it uses `renameat2(RENAME_NOREPLACE)` and fails closed
where that is unavailable (only non-Linux development machines fall back to a check). A
cross-device source that changes after the verified copy stays in place and the copy stays in
the Trash. The removal deletes only entries (by device and inode) that were present when the
copy started; anything added or replaced afterwards is left and reported as `not part of the
verified copy`. A concurrent writer can still race the single unlink of an entry between its
check and its removal; the source tree is not isolated during the copy.

`maintenance:daily` runs `host:prune --apply` on the Mac, pc host and VM, and `host:prune` runs the same retention
script sequentially inside running `dotfiles-v2` and `proj-*` containers (via `lib/maintenance-containers.sh`). Set
`DOTFILES_TRASH_RETENTION_DAYS` in the global mise config (`unix/home/.config/mise/conf.d/dotfiles.toml`) to choose the
single retention period (default `7` days, D191 / #1348) for both the Trash (Linux freedesktop Trash and macOS
`~/.Trash`) and unused scratch (`DOTFILES_SCRATCH_ROOT`, `~/.cache/gate-remote.*`, and dev-owned container `/tmp`
entries including `/tmp/gate-*`). Preview removals with `mise run host:prune`. Age starts at the later of the deletion
date in the `.trashinfo` file (on macOS the date the file system gives an entry when it comes into a folder, because
Spotlight has none for `~/.Trash`) and the timestamp in the entry name. Entries with no usable
date or a different owner stay in place. Orphan records must also be older than the retention period by modification
time. Unused scratch folders are moved to Trash only when their deepest entry mtime is older than the limit and no
backup/protected name, `.planning`, `.keep`/`.retain` opt-out marker, key/bundle/`.env` marker, registered worktree,
dirty/ignored/stashed/unpushed Git repo, active flock, Unix socket, process, lease or Docker container holds them.
The later of mtime and ctime counts, but for a hard-linked file below `.venv` or `node_modules` only its mtime, because
each new installation from the package cache renews the ctime in all old copies.
A Git repo with files marked `assume-unchanged` or `skip-worktree` (also a sparse checkout) stays, because `git status`
hides changes in them. In `~/.cache/gate-remote.*`, its own `head.bundle` and `*.pem` or `.keep` files inside
`.venv` or `node_modules` do not count as markers. In its `repo`, ignored folders that can be rebuilt (such as `.venv` or
`__pycache__`) may lie at any depth, but `target` and `.cache` only at the top. The commit named by `head=` in
`results/result.txt` counts as pushed. If that line is missing or does not name `HEAD`, the copy stays.

Where a `docker` command exists, each run reads the bind mount sources of all containers, running or stopped, and every
local folder that the options of a volume name (a bind, or the layers of an overlay). One rule decides which engines are
asked: every Docker connection this machine knows must answer. A connection is a context (also one in the folder
`DOCKER_CONFIG` names), `DOCKER_HOST`, or a socket where engines put theirs. If one does not answer within 10 seconds
per call, or its answer cannot be read, every scratch entry stays and the run names it, without the user part of an
address; the run fails once no run could ask for three days. A context without an address, or a list of contexts without `default`, keeps everything too. The only
connections left out are computers named in the code: on macOS the `ssh` context `pc`. A Mac with only the
command also goes on: the built-in `default` context alone, no file or link at its socket path and nothing else that
points at an engine. An entry that is a mounted
folder, holds one or lies inside one stays. On macOS, names that differ only in case or in how accents are stored count
as the same folder. To let the cleanup run again, start the engine or remove the context or the left-over socket.

A machine without a `docker` command goes on as if there were no Docker only when nothing points at an engine:
`DOCKER_HOST` and `DOCKER_CONTEXT` unset, no context, no engine socket and no engine data folder. Anything else keeps
every scratch entry, and the run names it. If an engine was uninstalled, remove what it left there. A scratch root must be a
folder named `tmp`, also behind a link, and may not be or contain `HOME`, `DOTFILES_REPOS_ROOT` or
`DOTFILES_WORKTREE_ROOT`.

### What is saved first

Before the task moves a scratch or container `/tmp` entry, it copies what people or agents wrote there (reports,
notes, tables, scripts, patches, small programs; a README or NOTES without a suffix too; at most 5 MB a file) to plain
folders that can be searched: `~/dev/saved-research.noindex/cleanup/<scratch|tmp>/<entry>.<time>/`, in a container
`/build/research/saved` on the `/build` volume, or where `DOTFILES_RESEARCH_DIR` points (never inside a Trash). Every file or folder that is
not copied is named with the reason, in the run's output and in `NOT-SAVED.txt` beside the copy: cloned repositories
(an entry only moves when they are clean and pushed), content that a remote branch of a checkout beside dotfiles-v2
holds, second copies, installed packages and toolchains, caches, build trees, hidden files and folders, and other
kinds of file (logs and program output among them). Cookie jars, saved browser state and netrc files are never
copied, nor is a file that betterleaks or its name marks as holding a key or password; in reports and notes only the
line with it is cut. If the copy or the scan fails, the entry stays and the run fails; free space or fix what the
warning names. An entry with more than 500 MB or 100,000 files to save stays without failing the run. Entries that
other tools put into the Trash are not saved.

The filter can be wrong, so what it refuses or cuts is never moved: if our list beside the copy names a file as
`possible key, password or cookie`, `sign-in or cookie file`, `not plain text` or with lines removed, the whole entry
stays where it is (#1855). Each run then prints one `KEEP` line with the name of our list and does not fail. The name is
`NOT-SAVED.1.txt` and so on when the entry brings a `NOT-SAVED.txt` itself. Line 1 of our list holds a code of its copy
and the number of files that the filter refused or cut; that number counts, so deleting lines below it frees nothing. If
no list there has such a line 1 (copies made before #1855 have none), the entry stays and the run fails. Create the
folder `aside` beside `scratch` and `tmp`, where the cleanup never looks, and move that copy into it; the
next run saves the entry again. To let an entry go, look at the originals that our list names, copy elsewhere what you
need, and delete those originals and their second copies (`same content as`); the rest is moved 7 days later. Where it
says `(a name that holds a key or password)`, look in the entry for a file with such a name, or delete the entry. A file
left out for its name (`name of a secret`), its kind or its size does not hold the entry back. `--dry-run` does not run
the filter, so it lists such an entry under `WOULD TRASH`.

An old entry stays if anything in its folders was added or removed in the last 7 days, for example by
`mv build ~/.Trash/build`. On the Mac this also holds after a removal that stopped half way: the rest goes 7 days later.

Only one applying run works at a time. A second one touches nothing, the Trash included, and fails only when the
first has been at it for more than a day.

After each move the task looks once more for processes, leases, containers and new writes, by the same rules as before
the move, and puts the entry back if a use began in between. If the old place is taken again by then, the entry stays in the Trash and the run fails.

Before moving an expired Linux Trash entry into `Trash/.prune-staging/payload`, the task writes a recovery record in
`Trash/.prune-staging/meta` with the selected object's identity, its record's identity and the deletion time.
The original `.trashinfo` stays in place until removal. Neither staging nor rollback can overwrite another file.
A later run retries an interrupted removal only with a matching recovery record. Inspect any unpaired objects manually.
The `trash-retention` doctor check uses the same scanner without writing. It fails on unfinished staging (Linux), an
unsafe layout or clock, inspection errors, or a live Trash entry more than two days past retention. On Linux an entry
without a deletion date is named in a warning and does not fail the check. On macOS it fails, because the file system
dates every entry, also one put into the Trash by hand.

On the Mac, macOS lets a program started in the background move things into `~/.Trash` but not open or list it (#1793).
The nightly run therefore only moves. Entries are deleted by a run that may list the folder: a landing
(`tasks/pr/land-after`, which never fails the land) or `mise run host:prune --apply` from a terminal. After a purge
that went through, landings leave the Trash alone for 20 hours. A landing's purge stops between two entries after 60
seconds and the next one goes on; a removal that is cut off half way (300 second limit) counts as new again. An entry
whose move still waits for its second look is kept. Two deleting runs do not overlap: the second finds the lock on
`~/.Trash` and says that another purge is running. A run that may not list says so, with the time of the last purge;
the check fails only when no purge run has finished for three days. Every other error fails as before.

Quote the path. If your shell expands `~` to the local home, the
task maps it back to the remote home. Add `--dry-run` to preview the move.

Agents use this task because dcg blocks `ssh pc 'mv ... Trash'`. See
[dcg upstream report drafts](dcg-upstream-reports.md).

## Cooling and hardware monitoring

The `linux,pc` bootstrap declares the NCT6775 module-load file, the NZXT H1
pump and radiator fan services, and the hardware watch and weekly heartbeat
timers. The timers start their static oneshot services. The cooling scripts
and unit files mirror the live files and have no automatic restart on file
changes. On a rebuild, verify the cooling units and tachometer readings
before putting the machine under load. The `cooling` line in `mise run pc:doctor`
checks both units and reads the pump and radiator fan speeds from hwmon.

Restore `/usr/local/sbin/hw-heartbeat`, `/usr/local/sbin/hw-notify`,
`/usr/local/bin/ntfy-qr`, and the root-only `/etc/hw-watch/ntfy-topic`
from the private machine configuration before enabling the monitoring timers
on a rebuild. These files carry host-specific notification details. Without
them, hardware watch still logs sensor readings to the journal, but phone
and desktop alerts and the weekly heartbeat are unavailable.

### When pc is off or stuck at start (D286)

Every other alert about pc is sent by pc itself, so none reports a power loss. `pc-silent.timer` leaves a message with
ntfy.sh every 10 minutes that is due in 30 minutes and replaces the one before it. When pc goes silent, nobody replaces
it and the phone gets "pc is silent" 20 to 30 minutes later. It comes once, with no reminder and no "it is back".
The regular ten-minute schedule uses 144 of the 250 messages per day that ntfy.sh allows per internet address.
That leaves about 106 for all other senders at home. Retries and manual renewals can reduce that margin.

- **Restarts:** the timer renews the message one minute after pc starts, so a restart raises no alarm while pc is away
  for less than about 18 minutes. A restart that hangs at the BIOS screen or the disk password does raise it.
- **Before you turn pc off on purpose:** run `ssh -t pc sudo systemctl start pc-silent-cancel`. It stops the timer and
  deletes the waiting message; an error means that the message still comes. The iPhone app may show an empty row.
  The timer starts again at the next boot, or with `ssh -t pc sudo systemctl start pc-silent.timer`.
  Running `mise run pc:apply-system --apply` after cancellation can also restart it before shutdown.
- **False alarms:** two missed renewals in a row are enough, so 10 to 20 minutes without internet at home or without
  ntfy.sh can also look like a silent pc.
- **Renewal failures** appear in `journalctl -t pc-silent`. A short outage leaves the timer running. Only a completed
  HTTP 200 renewal updates `/var/lib/pc-silent/renewed`. Cancellation also requires HTTP 200 and leaves that file alone.
- **Health check** — `mise run pc:doctor` reports `pc-silent-renewed` as failed if the shared, root-only
  `/etc/hw-watch/ntfy-topic` is missing, unreadable or blank, or if there is no successful renewal in the last 24 hours.
  On first installation, allow a minute for the timer to run. Check the journal and restore the private file if needed.
  Never print its contents.

## Temporary CPU limit

Until pc has its new case and cooler, keep the 1.5 GHz maximum across restarts (D442, #1668).
The installed `cpupower` package supplies [the boot service](https://github.com/gregkh/linux/blob/v7.3.7/tools/power/cpupower/cpupower.service.in).
Its [start script](https://github.com/gregkh/linux/blob/v7.3.7/tools/power/cpupower/cpupower.sh)
uses only `frequency-set -u` when [the configuration](../unix/home/.config/mise/assets/pc/cpupower-service.conf)
sets just `MAX_FREQ` in kHz. It leaves the minimum and governor alone.

After sync, preview with `mise run pc:apply-system --allow-runner-change`, then add `--apply` when the slots are idle.
This installs `/etc/default/cpupower-service.conf` and enables and starts `cpupower.service`.
The `cpu-limit` row in `mise run pc:doctor` checks boot enablement and each thread's `scaling_max_freq`
against the managed file. After the hardware change, disable the service and restore the package defaults
when retiring the declarations and check.

No extra boot ordering is needed on this Ryzen. [Omarchy](https://github.com/omacom/omarchy/blob/c93d4aebb176700bcd64f25fd561f776e0fd34b6/bin/omarchy-powerprofiles-set)
calls `powerprofilesctl`. Its [frequency reset](https://github.com/omacom/omarchy/blob/c93d4aebb176700bcd64f25fd561f776e0fd34b6/install/hardware/n1x.sh#L6-L49)
is specific to Arm N1x machines. [Power Profiles Daemon's AMD driver](https://gitlab.freedesktop.org/upower/power-profiles-daemon/-/blob/0.30/src/ppd-driver-amd-pstate.c#L188-260)
sets the governor, energy preference, boost and minimum. [Linux CPUFreq](https://github.com/gregkh/linux/blob/v7.3.7/drivers/cpufreq/cpufreq.c#L582-L604)
keeps boost separate from the [user maximum](https://github.com/gregkh/linux/blob/v7.3.7/drivers/cpufreq/cpufreq.c#L741-L759),
and [amd-pstate](https://github.com/gregkh/linux/blob/v7.3.7/drivers/cpufreq/amd-pstate.c#L643-L672)
[clamps the minimum to that maximum](https://github.com/gregkh/linux/blob/v7.3.7/include/linux/cpufreq.h#L504-L517).

## Applying system files

`pc:sync` bootstraps only `dotfiles,tools,task`, and `pc:up` installs mise and then runs `pc:sync`.
Neither applies the `files`, `services` or `firewall` parts (nor `packages` or
`linux-systemd-units`), so a merged change to pc's system files does not reach the host by itself;
`mise run pc:doctor` reports it as `pc resources differ` with the command to run.

`mise run pc:apply-system --apply --allow-runner-change` installs `/etc/sysctl.d/90-dotfiles-dev.conf` (the D46
development values and the job fence's bridge value) and loads it at once. The pc doctor checks the file and the live values.

`mise run pc:apply-system` is the guarded path (`--host` selects another alias):

1. It takes the `pc-sync.lock` flock, requires a clean checkout on `main` whose HEAD is contained in
   `origin/main`, requires `~/.config/mise` linked to that checkout, and exits 4 when pc is offline.
   It never advances the checkout; run `pc:sync` first to pick up a merged change.
2. It prints `mise bootstrap plan` classified (`CHANGE`, `RUNNER`, `MANUAL`, `REFUSE`, `RESTART`) plus
   user-unit drift from `mise bootstrap linux systemd-units status --json` and the
   `--only files,services,firewall,linux-systemd-units --dry-run` output. Without `--apply` it stops here.
3. Only an allowlist of resources applies without a flag (smartd, scrutiny, disk-health, the hw-watch,
   hw-heartbeat and pc-silent units, the agents-secrets service and timer, the btrfs scrub timer, the cooling scripts; cooling services need the flag). Every other file, directory,
   service or firewall resource (`gha-slot*`, `gha-fence*`, `/etc/gha-runner/*`, `/etc/ufw/*`,
   `acu-trial`, docker, CDI, anything new) is runner-affecting: it is refused unless
   `--allow-runner-change` is passed, and then the task checks every `pc-x86-*` runner container for a
   `Runner.Worker` process, twice (preview and right before applying), and refuses (exit 5) while any
   slot runs a job, `docker ps` or the unit inventory fails, or any single active slot unit has no matching
   container (matched per slot, `pc-x86-<slot>-<timestamp>`). After the recheck the task stops every active
   `gha-slot@*` unit (bounded 90 s) to close job admission and starts them again on every exit path (exit 7 if one
   does not come back). Residual risk: `gha-slot` has no maintenance hook, so a job accepted between the final idle
   check and the stop completing is cancelled by the stop; it never runs beside the apply. A classifier
   crash or unknown exit code also refuses (exit 6).
4. `--apply` runs `mise bootstrap --only files`, `daemon-reload`, then
   `--only services,firewall`. When a user unit differs, the task then runs `--only linux-systemd-units`.
   This part acts on every declared user unit, so the runner guard checks all their names. Files do not notify services, so the task itself runs
   `systemctl reload-or-restart` for exactly the units that were active before and whose file changed
   (`cpupower`, `smartd`, `scrutiny`, the `hw-watch`, `hw-heartbeat` and `pc-silent` timers, and `systemd-modules-load` for
   `br_netfilter.conf`), even when a later stage failed (exit 9). Restarts are queued in
   `~/.local/state/dotfiles-v2/apply-system.pending-restarts` before the files stage; a failed files stage keeps them
   queued, the next `--apply` retries them (even on a clean plan) and drops each entry only when its restart
   succeeds. A changed `90-dotfiles-dev.conf` is queued as `systemd-sysctl.service`, but the task only runs
   `sysctl -p` on that file: a full run re-applies every sysctl file (systemd's sets `rp_filter` on all interfaces).
   Both systemd units are queued even when they failed at boot.
   It never restarts `gha-fence` or the cooling units.
5. Without a runner drain it compares every `gha-slot@*` `ActiveEnterTimestampMonotonic` before and after (exit 7 if one
   moved) and re-plans, failing with exit 8 when drift remains.

## pc updates

Owner rulings D121-D125 (`docs/decisions/decisions-log.md`): pc exists to carry the latest drivers
and updates for containers and the GitHub self-hosted runners, updates run automatically in a window
and are reported after, the pool is drained before a reboot, and release candidates stay on.
This replaces the earlier rule that upgrading pc needs owner approval each time.

| Piece | What it does |
|---|---|
| `mise run pc:update --detect` | Hourly detector (`pc-update-detect.timer`). Runs `checkupdates` on a temporary database, refreshes fwupd metadata (`sudo -n fwupdmgr refresh --no-remote-check --json`) and reads `fwupdmgr get-upgrades --json` under class `firmware` (a failed read is an error, never "nothing pending"), keeps the relevant classes (kernel, firmware and drivers; container runtime and tailscale; mise and jdx tooling; Omarchy; firmware), checks `arch-audit`, Omarchy tags and the `actions/runner` release, and writes `~/.local/state/dotfiles-v2/pc-update/detect.json`. |
| `mise run pc:update --plan` | Runs the detector (refreshing `detect.json`) and prints what a run would do. Stops and restarts nothing. |
| `mise run pc:update --dry-run` | The same preflight and a report of what would be drained and stopped. Takes Omarchy's lock and refreshes `detect.json`, but stops nothing, writes no run state and sends no notice. |
| `mise run pc:update` | The update: take Omarchy's lock, drain the `gha-slot` runners (cap 30 minutes, exit 5 and restore when a job outlives it), stop containers cleanly after naming the busy guests (a run by hand stops them anyway), run `omarchy update -y` (never `pacman`), install allowlisted fwupd firmware (D400; see below), reboot only when it is needed and pc can start alone (see below), then bring Docker, containers and runners back (`pc-update-resume.service`), read firmware results from `fwupdmgr get-history --json`, run `pc:doctor` and `ready:table --targets pc`, and write `last-report.json`. |
| `pc-update-window.timer` | Runs `pc:update --scheduled` every 30 minutes from 02:00 to 05:30. It does nothing unless a relevant update is pending, and it defers when a runner job is active or a guest is busy: an exec session, a Tailscale SSH login, an agent process, or a guest it cannot read. A container's own health check does not count. It checks the guests again right before the first container stops. A failed run is tried again after 20 hours; a failed or cut-off update pauses the timer (see below). |
| `/usr/local/sbin/hw-notify` | Carries the report to the owner (via `sudo -n`). |
| doctor `pc-updates-current` | Red while nightly updates are paused. Also red when a relevant update has been pending longer than one window plus grace (30 hours), when the detector state is older than 3 hours or missing, or when a reboot has been owed for more than 24 hours (`restart needed, held: <reason>` while the start is unproven). While red, it also names what the last nightly run deferred for: the guest, the kind of session or process, and its age. Skipped in repo scope and when pc is unreachable. |
| doctor `pc-snapshot-limit` | On pc: red when snapper's live limit differs from the declared one, when more snapshots exist than that, or when snapper cannot be read. |

### Restart only when pc can start alone

pc's disk is encrypted, so a restart ends at a password prompt unless the boot image holds a key (#678).

- **Needed:** Omarchy's `reboot-required` marker exists, no package owns the running kernel's modules any more
  (`pacman -Qo`), or `fwupdmgr check-reboot-needed --json` reports a staged firmware update. When pacman or
  fwupdmgr cannot tell, that is not a reason to restart; the doctor row says so.
- **Allowed:** there is exactly one boot image in `/boot/EFI/Linux`, it is for the installed kernel, it contains the
  `encrypt` hook and `crypto_keyfile.bin`, and that key opens the disk (`cryptsetup open --test-passphrase`). The start
  options in the image and in every entry of `/boot/limine.conf` name exactly that disk (`cryptdevice=`) and no other key
  (`cryptkey=`), and `root=` uses the name that `cryptdevice=` gives it; Limine's win unless Secure Boot is on. The entry
  that Limine starts by itself (`default_entry`, `timeout`) starts this image, and its checksum in `limine.conf` is current.
  A second `limine.conf`, or one in an unknown form, means no. The key is only copied and unpacked in a private memory mount.
  Anything missing, doubled or unreadable means no.
- Both are checked when a run starts and again right before the restart. While the answer is no, nothing is stopped for
  the restart, updates still run, and the report says `restart needed, held: <reason>`. A held restart does not make the run itself fail.
- `mise run pc:update --plan` prints both answers and changes nothing.
- If a restart is still needed after pc restarted, or pacman or fwupdmgr cannot tell, the run fails, so the next try waits 20 hours.

### Firmware updates (D400)

Owner ruling D400 (27 December 2026, "All but mainboard and SSD"): Secure Boot signature lists and small
peripherals install unattended in the nightly window; mainboard BIOS and SSD/NVMe updates wait for the owner's yes.

- **Metadata refresh:** `pc:update --detect` calls `sudo -n fwupdmgr refresh --no-remote-check --json` instead of
  enabling `fwupd-refresh.timer`. fwupd's built-in refresh interval skips network work (exit 2) while metadata is
  fresh, and any refresh or `get-upgrades --json` error surfaces directly in `detect.json` and `pc-updates-current`
  rather than being hidden by `fwupd-refresh.service`'s `StandardError=null` and `SuccessExitStatus=2 101`.
- **Allowlist:** Nightly installs run after `omarchy update -y` and before the restart check, using
  `sudo -n fwupdmgr update --no-reboot-check --no-metadata-check --assume-yes --json -- <device-id>` (never
  `--force`, `--allow-older`, or `--allow-reinstall`). Selection is strictly by fwupd plugin name (`uefi_dbx`,
  `uefi_db`, `uefi_kek`, wireless receiver plugins such as `logitech_hidpp`, `pixart_rf`, `corsair`, `steelseries`,
  `lenovo_accessory`, `nordic_hid`) or explicit device GUID, never by display name. System Firmware
  (`uefi_capsule`), SSD/NVMe (`nvme`, `ata`, `scsi`), and every unknown plugin are reported as `waits for your yes`.
- **One attempt per device and version:** Before running `fwupdmgr update`, `pc_update.py` records
  `<device_id>=<version>` in `~/.local/state/dotfiles-v2/pc-update/firmware-attempts.json` (failing closed if an
  existing file is unreadable). A failed or stuck version (such as upstream `fwupd#11587` on ASUS AMI boards) is
  never retried automatically; a newer version gets its own single attempt.
- **Result verification and failure isolation:** After a reboot (`pc-update-resume`), or immediately for live
  non-reboot devices, `pc_update.py` reads `fwupdmgr get-history --json` and writes the outcome into the run report.
  A failed firmware install or failed history result turns the report red, sends a high-priority notice, and leaves
  `omarchy-update` unpaused so package updates continue.
- **Mainboard BIOS vendor check:** Left out because no stable machine-readable vendor source exists for pc's ASUS
  mainboard (ASUS does not publish desktop motherboard BIOSes on LVFS; the undocumented
  `rog.asus.com/support/webapi/product/GetPDBIOS` returns HTTP 404 and
  `www.asus.com/support/api/product.asmx/GetPDBIOS` returns `FAIL` without internal product hashes and session cookies).

### One root snapshot

pc keeps one root snapshot (#1102) until omacom/omarchy#23872 keeps Docker data out of the root snapshots.
`/etc/snapper/configs/root` is declared in `config.pc.toml`; the lock-step sync does not apply it, so a change needs
`mise run pc:apply-system --apply`.

`omarchy update` takes its snapshot first and then removes the older one. A retry after a failed update would therefore
delete the last good snapshot, so the nightly runs pause instead (D195):

- The nightly runs pause when `last-report.json` shows a failed run whose `omarchy-update` step failed, or that was cut off
  (`update-failed`) before that step was recorded. An unreadable report pauses too. A missing one does not: no run has
  finished yet.
- An update step that ended ok does not pause, even when `pc:doctor`, the ready table, a container or the reboot failed
  after it. The notice reports those, and the next try waits 20 hours.
- To resume, check pc and roll back first if you need the snapshot. Then run `mise run pc:update`. Only a run that does the
  update step ends the pause: a refused or busy run, or one that only recovers a dead run or reboots, keeps it.
- Known limits: a run killed while it drains, or after a good update but before its report, also pauses. So does the
  recovery of a run that stopped before its update and could not start everything again. While `run.json` exists, the
  doctor row does not show a pause; the notice does. An update that ends ok but leaves a broken system does not pause.

The schedules are mise-declared systemd user timers <!-- env-policy: ok only the Mac host and VM declare the launchd job that keeps a pitchfork supervisor running, a mechanism --> like `host-reclaim` and `harness-upgrade`. Apply them with
`mise run pc:apply-system --apply` (add `--allow-runner-change` for the runner Dockerfile).

`/etc/gha-runner/Dockerfile` is tracked at `unix/home/.config/mise/assets/pc/gha-runner.Dockerfile`
and the mise upgrade groups bump it ([upgrade-prs.md](deps/upgrade-prs.md)): the `gha-runner` group
moves `RUNNER_VERSION`, `SCCACHE_VERSION` and `UV_VERSION`, and the `mise` group moves `MISE_VERSION` with
its digest. A just-in-time runner cannot turn off self-update: `--disableupdate` is a
configure-time flag and JIT configuration has no such field, so the pinned `RUNNER_VERSION` is what keeps
runners current.

Known gaps: `arch-audit` is not installed on pc, so the advisory source reports `unavailable` until it
is added; Omarchy tags are report-only (a tag newer than the installed package cannot be installed until
Arch carries it); mainboard BIOS comparison against ASUS's website is omitted because ASUS provides no
stable machine-readable API and does not publish desktop BIOSes on LVFS.

## Disk health

pc's only drive is a Sabrent Rocket 4.0 1TB NVMe (`/dev/nvme0`, btrfs on `/dev/mapper/root`). Its
lifetime `media_errors` read 2455 on 2026-11-30. btrfs device stats were all 0, the kernel log had no
I/O errors in 30 days, a full scrub found nothing, and SMART passed, so the count is treated as
historical. The accepted value is `NVME_MEDIA_ERRORS_BASELINE` in
[`disk-health.conf`](../unix/home/.config/mise/assets/pc/disk-health.conf), deployed to
`/etc/disk-health.conf`. `hw-watch` and `mise run pc:doctor` both read it.

The `linux,pc` bootstrap declares:

- **smartd:** `/etc/smartd.conf` watches `/dev/nvme0` and alerts on a critical warning, any increase
  in media errors or in the error-log count, and a temperature of 80 C or more. An alert runs
  `/usr/local/sbin/smartd-notify`, which writes to the journal (`journalctl -t smartd-notify`) and
  calls `hw-notify` when that private helper exists. Error-log entries that are only "Invalid Field in
  Command" from monitoring queries are logged as info, not alerts.
  smartd keeps no state across restarts, so an increase that happens while it is down is not alerted;
  `hw-watch` and `pc:doctor` still cover `media_errors`.
- **Scrutiny:** `scrutiny.service` runs the pinned omnibus image on the tailnet address of pc at
  `SCRUTINY_PORT` (8087), never on the LAN. It has `--device /dev/nvme0` plus `SYS_RAWIO` and
  `SYS_ADMIN` (both required for NVMe by the Scrutiny README), and no `--privileged`. Its config and
  history live in `/var/lib/scrutiny`. The `images` mise upgrade group bumps the image tag and digest.
- **Monthly scrub:** the upstream `btrfs-scrub@-.timer` scrubs `/` once a month.

Open `http://<pc tailnet address>:8087` and read the NVMe card. The drive is healthy while the status
stays "Passed", the critical warning is 0, `Available Spare` is above its threshold, `Percentage Used`
is well below 100, and the media-error and error-log counts stay flat on the history graph. Only a
rising line matters: the lifetime totals are historical.

If `media_errors` grows (the `nvme-media-errors` line of `pc:doctor` fails, `hw-watch` logs
`ERR NVMe media_errors rose`, or smartd alerts):

1. Run `sudo btrfs device stats /` and `journalctl -k --since -30d | grep -i -E 'nvme|btrfs.*error'`.
2. Run `sudo btrfs scrub start -B /` and read `btrfs scrub status /`.
3. Check `sudo smartctl -x /dev/nvme0` for a critical warning, spare below threshold or heat.
4. If any of these show errors, back up and plan a drive replacement. If all are clean, the growth
   needs a second look before accepting it: only then raise `NVME_MEDIA_ERRORS_BASELINE`
   in `disk-health.conf` in a reviewed change.

`mise run pc:apply-system --apply` deploys these files and reload-or-restarts `smartd` or `scrutiny`
when it was already active and its file changed (see "Applying system files").
