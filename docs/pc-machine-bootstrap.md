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

## Applying system files

`pc:sync` bootstraps only `dotfiles,tools,task`, and `pc:up` installs mise and then runs `pc:sync`.
Neither applies the `files`, `services` or `firewall` parts (nor `packages` or
`linux-systemd-units`). The nightly `pc:update --scheduled` window applies them (D156, see
[pc updates](#pc-updates)): it runs `pc:apply-system --apply --allow-runner-change --unattended`, so a
merged change to pc's system files reaches the host the next night without a manual step. Until then, and for
the content the nightly run holds (firewall content without a check, a slot not declared running, a slot table with an
undeclared live slot, a user systemd unit), `mise run pc:doctor` reports the drift as
`pc resources differ` with the command to run.

After syncing the merged D46 change, the owner can install and load the pc development
sysctls with `mise run pc:apply-system --apply --allow-runner-change && ssh -t pc sudo sysctl -p /etc/sysctl.d/90-dotfiles-dev.conf`.
The pc doctor checks both the mise-managed fragment and the four effective kernel values.

`mise run pc:apply-system` is the guarded path (`--host` selects another alias):

1. It takes the `pc-sync.lock` flock, requires a clean checkout on `main` whose HEAD is contained in
   `origin/main`, requires `~/.config/mise` linked to that checkout, and exits 4 when pc is offline.
   It never advances the checkout; run `pc:sync` first to pick up a merged change.

2. It prints `mise bootstrap plan` classified (`CHANGE`, `RUNNER`, `MANUAL`, `REFUSE`, `RESTART`) plus
   user-unit drift from `mise bootstrap linux systemd-units status --json` and the
   `--only files,services,firewall,linux-systemd-units --dry-run` output. Without `--apply` it stops here.

3. Only an allowlist of resources applies without a flag (smartd, scrutiny, disk-health, the hw-watch
   and hw-heartbeat units, the agents-secrets service and timer, the btrfs scrub timer, the cooling scripts; cooling services need the flag). Every other file, directory,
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
   (`smartd`, `scrutiny`, the `hw-watch` and `hw-heartbeat` timers), even when a later stage failed (exit 9). Restarts are queued in
   `~/.local/state/dotfiles-v2/apply-system.pending-restarts` before the files stage; a failed files stage keeps them
   queued, the next `--apply` retries them (even on a clean plan) and drops each entry only when its restart
   succeeds. It never restarts the cooling units, and `gha-fence` or `ufw` only under `--unattended` or from
   a restart that such a run left queued (item 7).

5. Without a runner drain it compares every `gha-slot@*` `ActiveEnterTimestampMonotonic` before and after (exit 7 if one
   moved) and re-plans, failing with exit 8 when drift remains.

6. `--unattended` (what the nightly run passes) refuses the whole run with exit 6 and one line per held resource:
   - `FIREWALL` when firewall content the run has no check for would change: a `firewall` resource, or a file
     or service whose name carries `ufw`, `fence`, `netguard`, `iptables`, `nftables` or `firewall` and is
     not one of the seven below.
   - `HELD` for a `gha-slot@*` service whose declared state is not `running`. The task starts every slot it
     drained again, so stopping a slot stays the operator's procedure (explicit stop first, step 8 of the
     slot rollback above).
   - `HELD` for `/etc/gha-runner/runner.json` when the live file names a slot the declared file does not
     (a qualification candidate added with `gha-slot slot add`, which the apply would remove), or when the
     two slot tables cannot be compared. The run holds the lock `gha-slot slot add` takes (a lock on the
     runner config directory) from that comparison until it exits, so a candidate cannot be added in between;
     while `gha-slot` holds it the run exits 75 and the next slot tries again.
   - `SELF` for any user systemd unit (`linux-systemd-unit`) that would change. The nightly run is itself
     one of these units and the units stage has no name filter, so applying them from inside the run could
     stop the run half way. Apply them by hand with `pc:apply-system --apply --allow-runner-change`.

   The by-hand apply runs without `--unattended`, so it does not hold a slot change: when a `HELD` line is
   printed with a `FIREWALL` or `SELF` line, finish the slot procedure first (the task prints the by-hand
   command only when no slot is held).

   Bootstrap applies by part and has no per-file filter, so one held resource holds the other changes of that
   night too. Without the flag the task behaves as before.

7. `--unattended` applies the declared firewall content (D157): `/etc/ufw/before.rules`,
   `/etc/ufw/after.rules`, `/etc/gha-runner/fence.rules`, `/etc/gha-runner/fence6.rules`,
   `/etc/systemd/system/gha-fence.service`, and the `ufw` and `gha-fence.service` services. Each prints an
   `FWAPPLY` line. A manual run without the flag does neither of the two steps below for a change of its own: it writes the
   files unchecked and restarts neither unit, as before.
   - **Check before anything changes.** With `--apply`, before a slot is stopped or a file is written, the
     task parses all four declared rule files (`CHECK` lines) with `sudo -n iptables-restore --test --noflush`
     (`ip6tables-restore` for `fence6.rules`). The tool builds the ruleset and commits nothing. One rejected
     file ends the run with exit 6 and `firewall check failed`; nothing is applied. The check catches what
     the tool cannot parse (an unknown option, a bad port or address). It does not catch a rule that names a
     chain missing at load time, and it cannot tell a valid rule that blocks Tailscale or SSH. Measured on
     pc on 2026-12-19 (iptables 1.8.13, nf_tables): the four declared files parse with exit 0 under
     `sudo -n`, a copy with an unknown option or a bad port is rejected with exit 2, a copy with a rule for
     a chain that does not exist passes, and the loaded ruleset is the same before and after.
   - **Restart after the files stage.** A changed rule file or fence unit file queues `ufw.service` or
     `gha-fence.service` in the same restart queue as the other units: restarted only when it was active
     before, while the slots are still drained, and kept queued until a restart succeeds. A later `--apply`
     that finds one of the two still queued (the plan may be clean by then) runs the four checks and the
     slot drain again before it retries the restart, defers with exit 5 while a slot is busy, and refuses
     (exit 6) without `--allow-runner-change`; this is the one case in which a manual apply restarts them.
     The fence unit file itself has no check: a unit that fails to start leaves the rules loaded before.
   - **A failed restart** ends the task with exit 9 after the slots are started again. `gha-fence` loads each
     table in one `iptables-restore` commit and has no stop action, so a load that fails leaves the rules
     that were loaded before. `ufw.service` has no reload: a restart runs `ufw-init stop`, which removes
     ufw's chains and sets the built-in policies to ACCEPT, and then `ufw-init start`, which sets the default
     policies again (input and forward DROP on pc) and loads `before.rules`, the user rules and `after.rules`
     one file after another, reporting an error after loading what it could. A file that fails there
     leaves ufw partly loaded, possibly with input dropped and the accept rules of `before.rules` missing,
     until someone restarts it with a good file. There is no rollback: the earlier file content is not kept
     by the task, and no test of a failed ufw start has been run on pc.

On the pc host itself (`MISE_ENV` holds `pc`) the task runs its payload directly instead of over `ssh pc`,
which does not resolve from pc.

## pc updates

Owner rulings D121-D125 (`docs/decisions/decisions-log.md`): pc exists to carry the latest drivers
and updates for containers and the GitHub self-hosted runners, updates run automatically in a window
and are reported after, the pool is drained before a reboot, and release candidates stay on.
This replaces the earlier rule that upgrading pc needs owner approval each time.

| Piece | What it does |
|---|---|
| `mise run pc:update --detect` | Hourly detector (`pc-update-detect.timer`). Runs `checkupdates` on a temporary database, keeps the relevant classes (kernel, firmware and drivers; container runtime and tailscale; mise and jdx tooling; Omarchy), checks `arch-audit`, Omarchy tags and the `actions/runner` release, and writes `~/.local/state/dotfiles-v2/pc-update/detect.json`. |
| `mise run pc:update --plan` | Runs the detector (refreshing `detect.json`) and prints what a run would do. Stops and restarts nothing. |
| `mise run pc:update --dry-run` | The same preflight and a report of what would be applied, rebuilt, drained and stopped: a `system-files` step (the `pc:apply-system` preview: `nothing to apply` or the changes it would apply) and a `runner-image` step (`current` or the rebuild it would do). Takes Omarchy's lock and refreshes `detect.json`, but applies nothing, builds nothing, stops nothing, writes no run state and sends no notice. |
| `mise run pc:update` | The update: take Omarchy's lock, apply declared system files and rebuild a stale runner image (below), drain the `gha-slot` runners (cap 30 minutes, exit 5 and restore when a job outlives it), stop containers cleanly and list any that had a live agent, run `omarchy update -y` (never `pacman`), reboot only when the reboot marker or a kernel mismatch says so, then bring Docker, containers and runners back (`pc-update-resume.service`), run `pc:doctor` and `ready:table --targets pc`, and write `last-report.json`. |
| `pc-update-window.timer` | Runs `pc:update --scheduled` every 30 minutes from 02:00 to 05:30. It does nothing unless a relevant update, declared system-file drift or a stale runner image is pending, and it defers when a runner job is active. |
| `/usr/local/sbin/hw-notify` | Carries the report to the owner (via `sudo -n`). |
| doctor `pc-updates-current` | Red when a relevant update has been pending longer than one window plus grace (30 hours), when the detector state is older than 3 hours or missing, or when a reboot has been owed for more than 24 hours. Skipped in repo scope and when pc is unreachable. |

The schedules are mise-declared systemd user timers <!-- env-policy: ok the supervisor that runs pitchfork cron exists only on the Mac host and VM, a mechanism --> like `host-reclaim` and `harness-upgrade`. The nightly
window does not apply a change to them: it holds it (the `SELF` line under
[Applying system files](#applying-system-files)) and tells the owner; `mise run pc:apply-system --apply`
(add `--allow-runner-change` for runner content) applies one.

### System files and the runner image in the window (D156)

Every run (`--scheduled`, manual and `--dry-run`) first previews declared system files with
`pc:apply-system --allow-runner-change --unattended` and reads the runner image record. Both are
non-mutating and run before any slot is touched.

- **System files.** When the preview shows changes, the run applies them with the same task and `--apply`,
  inside Omarchy's update lock. `pc:apply-system` keeps its own guards: it refuses while a slot runs a job,
  stops the idle slots for the apply and starts them again. `pc:update` does not drain first, because the
  declared slot services are `running` and a slot it had stopped would itself read as drift. Exit 3, 5 or 75
  from the task (checkout not a clean `main`, busy slot, sync lock held) defers to the next 30-minute slot
  without a failure backoff. An answer the helper does not recognise is never read as a clean host: a failed
  apply is a failed run (one notice, then the 20-hour backoff), while a preview that cannot be read on a night
  with no update pending waits for the next slot, so one network blip does not hold a real update back.
  A blocker that stays for three consecutive slots (exit 3, an unreadable preview, an unreadable image
  state) is told to the owner once (`system-stuck.json` keeps the streak).
- **Declared firewall content is applied (D157).** The ufw rule files, the gha-fence rules and unit, and
  the two services are parsed first, applied, and `ufw` or `gha-fence` is restarted onto a changed file
  (item 7 of [Applying system files](#applying-system-files) says what the check covers and what a failed
  restart leaves). The report names the restarted units and says that firewall content was among the
  changes. A rejected rule file or a failed restart is a failed run: one notice, then the 20-hour backoff.
  That run stops there: no slot or container is stopped and no `omarchy update` or reboot follows, because
  a boot would start ufw from the same file. The same holds for an apply that timed out with firewall
  content in it, and on every later night while a restart of `ufw` or `gha-fence` is still queued (the
  task prints `FWAPPLY queue:firewall-restart` first thing) and that night's run did not get it through:
  a failed preview or apply ends the run as failed, a busy slot or a hold waits for the next slot, and
  no OS update runs either way. A hold does not clear by itself, so held content next to a queued firewall
  restart keeps OS updates stopped until the owner resolves the hold; the hold notice names the held
  resources and does not say that OS updates wait, too.
  Residual risk: a rule file that parses and still blocks the tailnet takes pc off the network with nobody
  watching, and the notice may not get out; the run does not test reachability.
- **Other firewall content is held.** A `firewall` resource or a firewall file or unit outside that list
  has no check, so `--unattended` makes the task refuse the night's apply, including the other changes of
  that night. The owner gets one notice per distinct set of held resources saying so, and `pc:doctor` stays
  red until `mise run pc:apply-system --apply --allow-runner-change` is run by hand (after the slot
  procedure, when a slot change is held the same night).
- **Two runner slot changes are held the same way.** A `gha-slot@*` service not declared `running` (the
  task would start the slot again after its drain, and the next slot would apply again), and a runner config
  on pc with a slot the declaration lacks (a temporary qualification candidate, which the declared file would
  overwrite). Both stay the operator's documented procedures.
- **User systemd units are held, too** (the `SELF` line above), with the by-hand apply as the remedy, under
  the same condition.
- **An apply that leaves a slot stopped ends the run.** Exit 7 from the task (a drained slot did not start
  again, or a slot restarted under it) is a failed run that stops no further slot or container and runs no
  `omarchy update`.
- **A held sync lock defers the whole run.** When `pc:apply-system` answers 75 (another `pc:sync` or
  `pc:apply-system`, or a `gha-slot` config edit, holds its lock), the run stops no slot or container and runs
  no `omarchy update` under it; the next slot tries again.
- **A timed-out apply is waited for.** The apply runs in its own process group. After 30 minutes the group
  gets SIGTERM (the task's exit trap starts the drained slots again) and the run waits up to 10 more minutes
  for every child to end. If something still runs, the run stops there with a failure notice: no slot or
  container is stopped and no `omarchy update` runs under a live apply.
- **Runner image.** Before this change nothing rebuilt `local/gha-runner` after its Dockerfile changed: the
  only builder is the manual `sudo gha-slot build` (`docker build -t <image> -f /etc/gha-runner/Dockerfile`).
  The run now rebuilds when `~/.local/state/dotfiles-v2/pc-update/runner-image.json` does not name the sha256
  of the Dockerfile on pc and the current image id; the record is written only after a successful build, so a
  failed build, a hand-applied Dockerfile and the first run all rebuild. Build first, swap after:
  `docker build -t` moves the tag only on success, so a failed build leaves the old image and the running
  slots as they were. After a successful build the run drains the idle slots and starts them again so they
  take the new image (a busy slot takes it at its next job).
- **Scope of a system-only night.** With no relevant update and no reboot owed, a scheduled run stops no
  container and runs no `omarchy update`.
- **Report.** The owner's notice ends with `system files: ...; runner image: ...` (what was applied and
  rebuilt, `nothing to apply`, or why a step was held or failed). A tick that changes nothing stays silent.

`/etc/gha-runner/Dockerfile` is tracked at `unix/home/.config/mise/assets/pc/gha-runner.Dockerfile`
and Renovate bumps its `RUNNER_VERSION`, `MISE_VERSION`, `SCCACHE_VERSION` and `UV_VERSION`
(`deps:bulk` carries the regex-managed pins: `RUNNER_VERSION`, `SCCACHE_VERSION`, `UV_VERSION`;
Renovate's dockerfile manager owns `MISE_VERSION` with its digest). A just-in-time runner cannot turn off self-update: `--disableupdate` is a
configure-time flag and JIT configuration has no such field, so the pinned `RUNNER_VERSION` is what keeps
runners current.

Known gaps: `arch-audit` is not installed on pc, so the advisory source reports `unavailable` until it
is added; Omarchy tags are report-only (a tag newer than the installed package cannot be installed until
Arch carries it).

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
  history live in `/var/lib/scrutiny`. Renovate bumps the image tag and digest.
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
