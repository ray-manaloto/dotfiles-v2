# Project containers

Every project other than dotfiles-v2 runs its agents inside its own dotfiles-v2 container on pc (D39).
The environment (tools, harnesses, rules, skills) comes from dotfiles-v2; the project only brings its
repository. The dotfiles-v2 container itself is unchanged by this.

## What a project guest is

`mise run container:up --project ray-manaloto/<repo>` (pc only) builds the same image as the dotfiles-v2
container and starts a separate guest named `proj-<repo>` (lowercased). The owner must be `ray-manaloto`,
because every lease mints from that one App installation, and `<repo>` may hold only letters, digits and
`-`, so no two repositories can map to the same guest, volumes or Tailscale name:

| Piece | Project guest | dotfiles-v2 container |
|---|---|---|
| Container | `proj-<repo>` | `dotfiles-v2` |
| Image tag | `dotfiles-v2:proj-<repo>` (a `--tag` must be that or `dotfiles-v2:proj-<repo>_<suffix>`) | `dotfiles-v2:dev` |
| `/workspace` | its own dotfiles-v2 checkout in volume `proj-<repo>-workspace`, cloned and updated only inside containers | `~/dev/containers/dotfiles-v2` on pc |
| Project checkout | `/project`, volume `proj-<repo>-project`, cloned inside the guest | - |
| Agent state volumes | `proj-<repo>-{build,board,claude,codex,opencode,zcode,tailscale,agy}` | `dotfiles-v2-*` |
| Lock | kernel `flock` on `~/.local/state/dotfiles-v2/project-locks/<daemon-id>/proj-<repo>.flock` on pc, held by one ssh session for the life of the run, during bring-up, explicit project sync and teardown; the kernel frees it when that session ends, which is the moment the holder dies or releases (a holder machine that vanishes without closing its connection holds it until sshd on pc notices) | - |
| Secrets | `agents:register proj-<repo> ray-manaloto/<repo>` → `/run/agent-secrets` (read-only) | `agents:register dotfiles-v2 ...` |
| GitHub token | lease `[leases.gh-<repo>]` in `unix/home/.config/fnox/agents.toml` | `gh-dotfiles-v2` |
| Tailscale SSH name | `proj-<repo>-pc` (tag `tag:dev-env`) | `dotfiles-v2-pc` |

Reserve a UDP port and a loopback TCP proxy port for each project name in
`docker/ubuntu/guest-ports.json`. The same TCP listener serves SOCKS5 and HTTP.
`container:up` validates reservations before building. Check the ledger independently with
`mise run doctor:explain guest-tailscale-ports`. The guest keeps its Tailscale state in its own
volume and its control socket in its own filesystem. Login shells expose the proxy port as
`DOTFILES_TS_PROXY_PORT`.

A guest that serves something on pc reserves the port in the same ledger, under `"tcp"`, keyed by the env var the
guest gets (`"tcp": {"KB_QMD_PORT": 10650}` for proj-knowledge-base-v2). Every port in the file is distinct. Guests
share pc's network (`--network host`), so there is no `-p`: the service itself binds `127.0.0.1:<port>`, which is pc's
loopback, and pc-hub's Caddy proxies to it. Binding `0.0.0.0` would serve pc's LAN and tailnet addresses past Caddy's
Tailscale auth; the `guest-state-port` doctor check fails on any listener beyond loopback.

### Host-backed guest state

`docker/ubuntu/guest-state.json` gives a project guest, by name, what its named volumes cannot: host directories that
survive recreation, the env pointing at them, its own tools and its pitchfork daemons. A guest with no entry is
launched exactly as before. `container:up` renders the entry with `docker/ubuntu/guest-state.jq`, resolving pc's home
at run time (it is never committed):

| Key | Effect |
|---|---|
| `home_binds` | `~/<path>` on pc bound read-write at the same absolute path in the guest (a real directory, never a symlink), so absolute paths recorded inside it (qmd collection paths) mean the same file on both sides; listed in `MISE_IGNORED_CONFIG_PATHS` <!-- env-policy: ok bind layout is a launch mechanism --> |
| `state_dirs`, `state_files` | env vars pointing into `/home/dev/.local/state/guest-state`, a bind of `~/.local/state/dotfiles-v2/guests/<guest>/state` on pc |
| `env` | literal values; `{NAME}` is replaced by that guest's reserved `tcp` port |
| `tools` | tools declared `lazy` in `config.container.toml`, installed by `container:up` for the guests that list them <!-- env-policy: ok per-guest install is a mechanism --> |
| `daemons` | pitchfork daemons (`config`, `dir`, `daemon`) started at every container start |

Every `env`, `state_dirs`, `state_files` and guest-ports.json `tcp` name lands in one env, so none may repeat another
or reuse a name the renderer sets itself (`MISE_IGNORED_CONFIG_PATHS`, `DOTFILES_GUEST_*`); `container:up` and the
`guest-state-ledger` doctor check refuse the entry.

The values reach a guest two ways: as container env (`docker exec`, the init process and the pitchfork supervisor it
starts) and as `/etc/dotfiles-v2-guest/env.sh`, a read-only bind that `/etc/profile.d/dotfiles-v2-env.sh` sources for
Tailscale SSH and other shells. `container:up` recreates a guest whose binds or env differ, and the persistent-mount
policy accepts a guest with all of its guest-state binds or, before its first such recreate, none. Each project guest
records the binds it was created with in its `io.dotfiles-v2.guest-binds` label: a bind removed from the entry is still
mounted on the old guest, and the policy accepts it (and `container:up` recreates the guest without it) only when that
record lists it. A failed run puts back the old guest's `env.sh` from this run's `env.sh.prev.<attempt>` backup,
whether or not the run stopped that guest, and never applies a backup an earlier run left (the next publish deletes it). On every container
start `start-tailscaled` runs `guest-daemons` in the background: it waits (bounded) for pitchfork and the guest's tools,
registers each daemon config with `pitchfork config add` and runs `pitchfork start <daemon>`; the supervisor it starts
inherits the container env. A missing daemon config is skipped, so the guest can land before the project's daemon does.
The user-global doctor checks `guest-state-binds`, `guest-state-dirs`, `guest-state-ignored` and `guest-state-port`
verify it from inside the guest (they skip elsewhere). `guest-state-dirs`, `guest-state-ignored` and `guest-state-port`
read the variables of the live session, which the push hook does not have (`dotfiles-sanctioned` passes on only an
allowlist), so they also skip under `DOTFILES_DOCTOR_SCOPE=repo`. A full `mise doctor project` in the guest and the
health check after a rollout still judge them.

proj-knowledge-base-v2 (owner, 2026-12-19: "KB owns all; hub runs in its container"): the store `~/dev/kb.noindex`;
`KB_STATE`, `OPENWIKI_CONFIG_DIR`, `CBM_CACHE_DIR`, `QMD_CONFIG_DIR` and qmd's `INDEX_PATH` (its `-wal` and `-shm`
files sit beside it) in the state bind; `KB_QMD_PORT`, `QMD_HOST=127.0.0.1` and `QMD_ALLOWED_HOSTS`; the lazy
`npm:@tobilu/qmd` pin (equal to pc-hub's `QMD_VERSION` while pc-hub still runs a hub); and the `qmd-hub` daemon from
`/project/pitchfork.toml`.

### mise from env-stripped launchers

Guests keep every tool in `/opt/mise` (`MISE_DATA_DIR`, image `ENV`, profile.d). A launcher that rebuilds the env
from an allowlist (shipkit's land hooks, Codex plugin MCP servers) drops `MISE_DATA_DIR` and `MISE_ENV`. The image
links mise's fallback data dir `~/.local/share/mise` to `/opt/mise`, and `/etc/mise/miserc.toml` selects
`env = ["container"]`, so such a process resolves the same toolset and configuration. A guest from an image before
this had an empty read-only fallback dir and no `/etc/mise/miserc.toml`: `container:sync` writes the file (bootstrap
part `files`) and then makes the link (`tasks/lib/link-mise-fallback.sh`); a folder with content is left alone and
reported. Until that sync, `tasks/pr/land-post` uses `/opt/mise` when `MISE_DATA_DIR` is unset (and stops with the
cause anywhere the default data dir is not writable). `mise-fallback-dir` checks the link, the file, and that the
Python named by `TE_PYTHON` and `PWF_TRUSTED_PYTHON` exists.

Container builds and guest bootstrap install the locked Tailscale stable release.
`config.container.toml` lists versions from the stable channel's JSON index, which names only a version whose
tarballs are published, and the `mise upgrade` `tools` group (docs/deps/upgrade-prs.md) bumps it.
On the Mac host, the owner installs the standalone macOS package from the
[Tailscale release-candidate channel](https://pkgs.tailscale.com/release-candidate/),
approves the system extension if prompted, and checks the result with `tailscale version`.

For the Mac target, use Docker Desktop 4.34 or later and enable **Settings > Resources > Network > Enable host networking** before running `container:up`. Apply the setting and restart Docker Desktop.

Project and dotfiles-v2 guests share the same runtime requirements. D46 calls for the privileges a
developer has on the corresponding native host, including those needed for low-level C++ work.
The normal login is `dev`. Docker launches use `-e container=docker` for guest detection and
`--restart unless-stopped` for restart behavior. `/project` is cloned only when the
volume is empty; an existing checkout is never reset, stashed or checked out, because agents' work
lives there. `container:sync --project` only fast-forwards it (see below). `container:up`
stops with "/project is not a checkout of <https://github.com/><repo>" when that checkout's top level
is not `/project` or its `origin` is another repository, and `container:shell` enters only such a
checkout, because the guest's token is leased for that one repository.

### Guest privileges (D46)

`tasks/lib/guest-run-flags.sh` is the one source of the launch flags. `container:up` (pc, mac and
project guests, and its preflight) and the `cpp:cert` throwaway guests all use it:

- `--privileged`, `--security-opt seccomp=unconfined` and `--security-opt apparmor=unconfined`;
- `--pid host`, `--ipc host`, `--network host` and `--cgroupns host`, but not the host UTS
  namespace, so each guest keeps its own hostname and Tailscale node. The launcher adds
  `--add-host <hostname>:127.0.1.1`, because under `--network host` Docker copies the host's
  `/etc/hosts`, and without that entry every `sudo` stalls resolving the guest name. The runtime
  check requires that entry, so a guest launched without it is recreated once.
  The image preflight sets no hostname;
- `--ulimit memlock=-1`, `nofile=1048576`, `core=-1` and `rtprio=99`;
- `--init` and `-e container=docker`. Docker starts its init only in a private PID namespace, so under
  `--pid host` the guest command runs under `containerd-shim-runc-v2`, a child subreaper that reaps
  the guest's orphaned processes;
- on pc only, binds of the host's `/sys/kernel/tracing`, `/sys/kernel/debug`, `/sys/fs/bpf` and <!-- env-policy: ok tracefs and debugfs exist only on pc, a mechanism -->
  (read-only) `/sys/kernel/btf`. A privileged guest gets a fresh sysfs without these nested mounts.
  On Docker Desktop the bind sources are not the Linux VM's kernel filesystems, so tracing and eBPF
  report unsupported-on-target there.

The guest bootstrap gives `dev` passwordless sudo (`/etc/sudoers.d/dev`). Tracefs, debugfs and bpffs
are root-only on the host, so `sudo bpftrace`, `sudo perf record -a` and tracepoint work run as they
would on a workstation. `docker/ubuntu/host-equivalent.jq` checks the same settings on a live guest
for `container:up`, `container:sync` and `env:doctor`, and requires every other runtime setting
(UTS namespace, read-only root, resource caps, sysctls, tmpfs, runtime, `/sys` binds) at Docker's
defaults. `--target local` certifies Docker Desktop; another local engine has no tracefs bind, so
R9 and R10 report unsupported-on-target there. The git-only workspace helper containers are
not development guests and keep Docker's default isolation. The pc doctor allows `--privileged` only
for the development guest names. Verify a guest with
`mise run cpp:cert --target pc --container <name> --only R2,R8,R9,R10,V2,V5,V6,V7`.

A live guest launched before these flags fails the runtime check, so `container:sync` exits 5 and
the lock-step sync runs `container:up`, which recreates it. Merging this change therefore rolls out
to the live guests: hold the sync (`mise run sync:hold --on`) until the owner approves the rollout
window.

**Run only trusted code in development and project containers on pc.** D46 treats pc as a single
trust domain. Under the approved configuration, a privileged guest sharing the host PID namespace
with `kernel.yama.ptrace_scope=0` can read every process on pc. D39 gives each project a GitHub
lease scoped to its repository to prevent accidental cross-repository actions. A malicious process
can still read credentials used by another project. Run untrusted or outside code only in an
isolated CI runner profile or an offload VM.

The guest's `/workspace` (dotfiles-v2) moves to the verified commit only when it has no local edits,
no local `mise.local.toml` and no commits the target lacks. Otherwise `container:up` stops before it
replaces the guest, restarting the old guest so you can push or discard that work inside it;
`--allow-drift` skips these checks: the branch moves anyway (local commits then survive only in the
guest's reflog), git keeps edits that do not conflict with the target and stops on ones that do, and a
local `mise.local.toml` stays in place.

The default dotfiles-v2 guest keeps its writable bind of the Docker host's dedicated
`~/dev/containers/dotfiles-v2` checkout on pc and Mac. Host sync selects the commit there.
Guest bootstrap uses `--from-dir /workspace`, links the mise configuration into that checkout,
and runs `host:trust`. Then `mise -C /workspace deps` creates or updates the checkout's
`.venv` and its bun packages. These writes are visible on the Docker host. D46 treats pc as one trust domain.
D39 project guests keep their own workspace volumes so a project's ordinary checkout operations
cannot accidentally change the host checkout used by dotfiles-v2 sync.

To update a running project guest in place, run
`mise run container:sync --project ray-manaloto/<repo> --ref main`. An optional `--sha`
pins a commit reachable from that ref. Sync checks the guest identity, mounts, runtime policy
and leased checkout at `/project`, starts one git-only helper container (`dotfiles-sync-helper-proj-<repo>-<owner>`,
with Docker's default isolation, a bounded `/bin/sleep` TTL, and only the existing workspace volume
mounted via `dotfiles-v2.require-existing=true`) so every Git command runs via `docker exec` using
the image's Git with `core.hooksPath=/dev/null`, pauses the guest while checking and moving its
workspace volume, drains any active exec sessions and stops and removes that helper without
`--force` before `unpause` (proving no helper process can still change files), then resumes the
guest and applies bootstrap. Each step logs
its elapsed seconds (`container:sync: step <name> <N>s`). Schedule this brief pause with the guest's users.
After bootstrap, sync runs `tasks/lib/project-checkout-ff.sh` inside the guest: `git fetch origin main` (by name, so a branch the remote deleted is never served from a stale tracking ref), then <!-- env-policy: ok the in-guest fast-forward is the sync mechanism, not a rule -->
`git merge --ff-only <fetched origin/main commit>` only when `/project` is on `main`, has no merge, rebase, cherry-pick,
revert or bisect in progress, has no modified or untracked files (including edits hidden by `assume-unchanged` or `skip-worktree`), and is 0 ahead and at least 1 behind.
Otherwise it leaves the working tree, branch and local commits untouched (only the `origin/main` tracking ref
moves, from a fetch with no tags, no pruning and a 120 second limit) and prints one `project checkout:` line with the
reason (`skipped: dirty (3 files)`, `skipped: on branch feat-x`, `skipped: 2 ahead, 0 behind`,
`skipped: rebase-merge in progress`, `skipped: 1 files hidden from status (assume-unchanged or skip-worktree)` (any such file skips, so a sparse checkout is never fast-forwarded), `skipped: fetch origin failed`, `skipped: origin/main does not exist`,
or `skipped: git refused the fast-forward: <git's message>`, for example when an ignored local file would be overwritten) or `already current at <sha>`; a
fast-forward prints the before and after sha. A skip never fails the sync.
If bootstrap fails, the workspace stays on the selected revision. Correct the reported
error and retry the pinned sync command in the diagnostic to finish applying that revision.
If sync retains the project lock (a `proj-<repo>` marker symlink next to the `.flock` file), check the reported checkout helper and guest on pc,
then clear the marker with the command the next run prints. A lock with no marker never needs clearing: it ends with its holder.
A `proj-<repo>` symlink can also be the live lock of a copy of the tasks from before the flock lock: confirm no such run is alive before clearing it.
If the holder machine loses power or network without closing its connection, later runs are refused as busy until sshd on pc sees the dead connection; nothing needs clearing.
Known limits (owner decision 2026-12-18, refs #1004): the lock frees when the holder's session ends, so in-container
work started by a hard-killed holder can still be running when the next run acquires; the follow-up is an in-guest work token probed at acquire.
Copies of the tasks from before this change use the old symlink protocol and do not see this lock (`container:sync --project`,
`container:down`, `container:up --allow-drift`) until those worktrees merge main.
After an interrupted bootstrap, use `docker top <guest-id>` on pc to confirm the bootstrap
and its children have exited. To inspect a paused guest's checkout, mount its existing
workspace volume read-only in a helper using the same guest image and compare Git's HEAD,
branch and target ref to the revisions in the diagnostic.
Confirm that the helper has stopped and verify the workspace revision and local changes
before resuming a paused guest. Release the reported lock only after confirming its
owner token still matches and recovery is complete.

Unattended jobs (default `container:sync`, `env:doctor`, the lock-step sync, harness upgrades) address only the
`dotfiles-v2` container, so they never recreate or change a project guest. Re-run
`container:up --project ray-manaloto/<repo>` by hand to move a guest to a newer dotfiles-v2 commit; it keeps the
volumes and recreates the container only when its image or runtime settings changed. Every re-run on a running guest stops it
for a moment, also with an unchanged image, so nothing but the guest's services may run in it; otherwise the run is deferred and
`/workspace` stays as it is ([what counts](shipping/lockstep-sync.md)). Files outside the volumes, such as `/tmp` and most of the home folder, go with the old
container: copy what you still need first. The fleet
registry declares `proj-*` containers and volumes, so `host:reclaim` leaves them alone.

### Git identity and VCPKG_ROOT in every shell

A guest commits as `Raymond Manaloto <1428022+sortakool@users.noreply.github.com>`: the managed
`unix/home/.config/git/config` carries both `user.name` and the noreply `user.email`, so no agent
sets identity variables. `VCPKG_ROOT` points at `/opt/mise/installs/github-microsoft-vcpkg-tool/latest`
(the symlink mise keeps to the newest install) from two places that must agree: the image `ENV`
(`docker exec`, any shell) and `/etc/profile.d/dotfiles-v2-env.sh` (Tailscale SSH and login shells, set only
when that install holds `scripts/buildsystems/vcpkg.cmake`, and replacing an inherited value that does not).
`doctor:guest-identity-env` probes both: a plain `docker exec` shell and a login shell started from a
scrubbed environment, like an ssh login. A project's own `mise.toml` `[env]` still
selects its pinned vcpkg wherever mise resolves it, for example through a shim. A running guest gets the git
identity (a symlink into its `/workspace`) when
`container:sync --project ray-manaloto/<repo> --ref <ref>` moves its workspace. `container:sync` runs bootstrap with
`--only files,dotfiles,tools,task`, so it also updates the declared system files and folders (the profile.d files,
`/etc/mise/miserc.toml`). Only the image `ENV` still needs `container:up --project ray-manaloto/<repo>` to recreate
the guest (volumes stay). Check every project guest with `mise run doctor:guest-identity-env`.

A mise bump alone does not need a recreate or end a session: when the guest's `mise` is older than the `min_version` floor of the
checkout being synced (the Dockerfile `FROM ghcr.io/jdx/mise` tag, the installed version, may be newer than the floor; the sync
brings the guest to the floor, not to the tag), `container:sync`
runs `sudo -n env HOME=/root MISE_YES=1 mise self-update <floor> --yes --no-plugins` inside the guest (the guest has passwordless sudo and a root-owned
`/usr/local/bin/mise`), re-reads `mise --version`, and continues only when it equals the floor. A running task keeps its old
binary (the swap is a rename). A guest at or above the floor is never touched. If the update fails the sync exits 5 with
mise's output and the usual `container:up` rebuild hint. `mise self-update` verifies the release signature before it replaces the binary.
Both the default and `--project` guests check the floor before moving `/workspace` (#1051).
A later failure leaves the newer mise in place, which is
the intended forward-only state. This covers the dotfiles guests and `--project` guests; the pc
host, the VM and the Mac reach the floor with `host:mise-install` (`mise.run` for a first install, `sudo -H mise self-update`
otherwise; `pc:up` and `vm:up` pipe it to their machine). Lock-step still runs `container:up` for
`ctr-pc` and `ctr-mac` when the Dockerfile `FROM` line changes (a changed image); when live sessions defer that recreate, the
in-place sync is what brings the guest's mise forward. The `guest-mise-not-below-pin` doctor row reports any
running guest below the pin.

The same preflight reads the selected commit's package declarations and locks from a temporary
archive. It compares the installed packages, apt snapshot and runtime source with those pins.
On drift it restores the image's pinned source and refreshes apt against that snapshot.
Only missing or mismatched packages trigger `mise bootstrap packages apply --yes` and a second status
check. A failure stops sync before checkout. Apt may already have installed some packages, so correct
the reported error and repeat sync to finish the repair.

After bootstrap, `host:harden-bins` and `mise-binary-integrity` check versions whose directory change
time is at least as recent as the start of the last complete hardening pass. Only a successful complete
pass records that time. A missing or day-old record forces a full scan. `maintenance:daily` runs a full pass
on the host and in each running development guest. To check an older installation immediately, use
`mise run host:harden-bins --full --dry-run`, then omit `--dry-run` to repair it. The separate
`mise-cache-writable` check never looks into the cache, because opening every folder there took up to two minutes under
load (#1861). It reads what the last pass over all owners found, and fails when that is over 36 hours old.
`maintenance:daily` makes a pass on the host and in each running guest. `container:up` and `container:sync` make one before the
guest's doctor when there is none, or the last one found something or is over 12 hours old, for at most 300 seconds. So a new foreign entry shows within about a day.

## Recording with rr on pc

On the Ryzen 9 5900X workstation, rr requires a CPU setting on every core. The
pc mise configuration installs the rr 5.9.0 helper as a root-owned file. The
`rr-zen.service` boot oneshot applies it and checks the helper's readback.
A systemd sleep hook restarts the unit after resume. The pc doctor checks the
unit's last result and whether the hook is executable.

After merge, `pc:apply-system` installs the files and enables the service through the pc mise configuration. Preview with `mise run pc:apply-system`. The classifier treats new system resources as protected. Once runner slots are idle, use `mise run pc:apply-system --apply --allow-runner-change`. The task checks slot activity and restores previously active slots after the apply.

## Sign-ins in containers and the VM

"Automatic" means nobody types anything. "Once" means once per container, kept on that container's volume (in the VM,
on its disk). Credentials are never copied from one container to another. "Project container" is `proj-<repo>`; the
`container:auth` task serves only those and takes `--project ray-manaloto/<repo>`. Run the `mise run` commands on the Mac
host and the others inside the container or VM.

| Tool | How it signs in | Automatic or once | Who does the step | How to check | Decision |
|---|---|---|---|---|---|
| GitHub (`gh`, `git`) | one-hour GitHub App lease in the read-only secrets mount | automatic | nobody | `gh auth status` | D147, D151, cs:D155 |
| Claude Code | `CLAUDE_CODE_OAUTH_TOKEN` from the secrets mount (a subscription `claude setup-token`) | automatic | nobody | `claude auth status` shows `oauth_token` | D54, cs:D155 |
| Claude Remote Control | full `claude auth login`; `mise run container:rc` or `mise run vm:rc` prints the step when it is missing | once | owner | `env -u CLAUDE_CODE_OAUTH_TOKEN ~/.local/bin/claude auth status` shows a login | D98 |
| Claude's coderabbit and graphify servers | `mise run container:auth --flow claude-mcp --server <name>`, or `claude mcp login "<name>" --no-browser` inside | once | owner, in a browser | For one project container run `mise run doctor:guest-mcp-auth --guest proj-<repo>`. Elsewhere use `claude mcp get "<name>"`. | D128 |
| Codex | `mise run container:auth --flow codex`, or `mise run bootstrap:codex-device-login` inside (both run `codex login --device-auth`); its `auth.json` is never copied | once | owner approves the code | `codex login status` | cs:D151, cs:D155 |
| Antigravity (`agy`) | the owner's Google login, seeded from the secrets mount; agy then refreshes its own copy | automatic | nobody | `agy login --status` | D167, D324 |
| OpenCode | no login: the default model is a free one | automatic | nobody | `jq -r .model ~/.config/opencode/opencode.json` ends in `-free` | cs:D154 |
| OpenCode's graphify server | `mise run container:auth --flow opencode-graphify`, or `opencode mcp auth graphify` inside | once | owner, in a browser | Run `opencode mcp list` in the project directory and look for `graphify` with status `connected`. | none |
| ZCode | project container: `mise run container:auth --flow zcode`; otherwise `mise run env:zcode-login --target <pc, mac or vm>` | once | owner, in a browser | the same command with `--status` | none |

OpenCode can list a stored Graphify credential in `opencode auth list` before the plugin registers
the server. If `opencode mcp list` says `No MCP servers configured`, repeat it in the same directory
after startup ([OpenCode #54192](https://github.com/anomalyco/opencode/issues/54192)). A list
that stays empty leaves the connection unverified. OpenCode 2.6.7 prints `✓ graphify  connected`.
The leading check mark can cause `container:auth` to report failure even when that row confirms
the connection ([#1519](https://github.com/ray-manaloto/dotfiles-v2/issues/1519)).

The 26 December check in the dotfiles-v2 container on pc covered GitHub, Claude Code, Remote Control,
Codex, agy and OpenCode. It confirmed only a stored credential for Graphify. The remaining rows
and the VM and project-container instructions come from the tasks, docs and cited decisions.

## GitHub and Claude logins in a project guest

These are credential-delivery mechanisms; the rules an agent follows are the same as on any machine (D103).

- **gh and git:** the host writes a 1-hour GitHub App installation token, limited to the guest's
  repository, to the raw `gh-token` and keyed `gh-token.env` in the same read-only mount. Both refresh after 30 minutes. The guest's `gh` is a
  wrapper (`~/.config/agent-secrets/bin/gh`, first on `PATH`) that reads the file at each call and
  passes the token to the real gh in its environment, so a long-running agent never holds an expired
  token and the token is never in argv or `docker inspect`. git uses it through the managed
  `credential.https://github.com.helper = !"$HOME/.config/agent-secrets/bin/gh" auth git-credential` (named by path: inside a
  mise task a bare `gh` resolves to mise's command-wrapper, which cannot start without `MISE_DATA_DIR`). The lease owns the gh and git credentials, so `gh auth login` and
  `gh auth setup-git` would only replace it. The Tart VM's base image ships Git Credential Manager, whose `configure` writes a
  `credential.helper` into `~/.gitconfig` after the managed one and hangs `git push`; `vm:up` and `vm:sync` retire it, and the
  `gh-credential-helper` doctor check (every environment that pushes) fails when git runs any other GitHub helper or a bounded
  `git credential fill` does not return.
- **Claude:** `CLAUDE_CODE_OAUTH_TOKEN` comes from `claude-oauth-token`; `claude auth status` shows
  `oauth_token`. Never pass `--bare`, which skips OAuth.
- **agy:** `agy-oauth-token` is a seed (`docs/secrets.md`, D324): `agents:secrets-write` writes it for every
  `proj-*` guest just like `dotfiles-v2` and the VM, `env.sh` exports `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`
  and copies the seed atomically to `~/.gemini/antigravity-cli/antigravity-oauth-token` only when the guest
  has none or the seed changed (moving any leftover `antigravity-oauth-token-unified-session` and
  `antigravity-oauth-token-unified` aside to `*.pre-seed` so the seeded file wins), and the guest's refreshed
  copy, conversation databases, settings, and `brain/` artifacts live on the project's labelled `-agy` volume.
  The `agy-login` row in `native-health` (`agy login --status`) turns red whenever a guest is signed out.
  Older guests with this directory in their writable layer are retained for operator migration.
- Details of the host side: [secrets.md](secrets.md). <!-- env-policy: ok credential-delivery docs split by where the secret lives -->

## Harness acceptance for every project guest

Lease mounts automate `gh`/git, the Claude inference token, and the agy seed. The remaining
logins are the owner's, once per guest, persisted on that guest's volumes; credentials are never
copied in. `container:guest-smoke` proves each harness inside the guest (it runs `env:smoke` there,
quota-gated, so a Mac-side run proves nothing about the guest), and `container:auth` relays each
owner-browser flow. Run them in this order, pinning the guest to a stated dotfiles ref:

```sh
mise run container:up --project ray-manaloto/<repo> --ref main        # or: mise run container:sync --project ray-manaloto/<repo> --ref main --sha <pin>
mise run container:guest-smoke --project ray-manaloto/<repo> --harness claude,codex,agy,opencode,zcode --dry-run
mise run container:auth --project ray-manaloto/<repo> --flow codex            # device-auth: approve at the printed URL/code
mise run container:auth --project ray-manaloto/<repo> --flow zcode            # Z.AI OAuth (env:zcode-login --project)
mise run container:auth --project ray-manaloto/<repo> --flow claude-mcp --server plugin:coderabbit:coderabbit
mise run container:auth --project ray-manaloto/<repo> --flow claude-mcp --server plugin:graphify:graphify
mise run container:auth --project ray-manaloto/<repo> --flow opencode-graphify
mise run container:guest-smoke --project ray-manaloto/<repo> --harness claude,codex,agy,opencode,zcode
mise run doctor:guest-mcp-auth --guest proj-<repo>
mise run ready:table
```

Every container start also records the zero-token preflight in the background
(`docker/ubuntu/harness-auth-receipt` runs `env:smoke --dry-run` for the five guest harnesses
under a 600 s timeout): the receipt lands in the guest's
`~/.local/state/dotfiles-v2/harness-auth-receipt.txt` with one line per run in
`harness-auth.log`. It never delays tailscaled or fails the start; the `--dry-run` command
above stays the strict, on-demand version.

Done when `container:guest-smoke` prints READY, `doctor:guest-mcp-auth` passes for the guest, and the
guest's `ready:table` cells are green. Two known edges: the Claude Remote Control full login stays
the human step in "First-run trust" above (`container:rc` prints it; `env -u CLAUDE_CODE_OAUTH_TOKEN
~/.local/bin/claude auth status` in the guest shows whether it already exists on the `-claude`
volume), and hermes is explicitly guest-excluded for now: it installs on the Mac host by a git method
(`~/.local/share/hermes-cli.noindex`, `mise run hermes:install`), and no hermes binary, volume, or
Nous login exists for a guest yet, so `env:smoke` there reports SKIP_MISSING (binary not found) — the
`guest-harness-tasks` doctor check pins this exclusion sentence. Select
`--harness claude,codex,agy,opencode,zcode` for acceptance until a guest install exists.
<!-- env-policy: ok credential-delivery docs split by where the secret lives -->

## Shipping and landing from a container or VM (G32-0)

Proven so far (issue 895): `pr:ship --preflight`, which runs the launcher, the task, the lease `gh`, `gh repo view` and
the `gh auth git-credential` helper (no gates, push or PR), and a `git push --dry-run` through the pre-push hooks.
`guest-ship-route` and PR 652 checked configuration and `gh` on the interactive PATH only; no real guest
`pr:ship` ran before 895. The doctor check `guest-ship-gh-preflight` exercises that path in every guest that has
the launcher, with or without its lease mount (it runs the pinned `main` copy, so it reflects a change only after it
merges); run `~/.local/bin/dotfiles-sanctioned pr:ship --preflight` in the guest to see it. The Tart VM
ships through the same sanctioned `pr:ship` path as every other environment (proven on 2026-12-13).

All targets follow the same D103 shipping contract through `~/.local/bin/dotfiles-sanctioned --slot pr:ship`
(which enforces D67 by running gates from a pinned export of `origin/main`) and `shipkit-land-gh`:

- **Launcher layout derivation:** `unix/home/.local/bin/dotfiles-sanctioned` inspects fixed lease
  mounts (`/run/agent-secrets` for containers, `/Volumes/My Shared Files/agent-secrets` for the VM)
  and `/opt/mise/installs` to set `MISE_DATA_DIR`, `MISE_CACHE_DIR`, `MISE_ENV`, and `container`
  without trusting caller-supplied values. The guest lease wrappers in `~/.config/agent-secrets/bin`
  come first when mounted. Next come the mise shims (`/opt/mise/shims` with guest installs, otherwise
  `~/.local/share/mise/shims`), the standalone mise directory, `~/.local/bin`, `/usr/lib/llvm-23/bin`
  when present, and the system directories.
- **Tool backends:** `unix/home/.config/mise/config.toml` and `config.container.toml` include
  `"pipx"` in `enable_backends` so `pipx:cpplint` and similar project linters resolve cleanly.
- **Ship identity and project shims:** `tasks/pr/ship` forwards `--author-email` (defaulting under
  a GitHub App lease from non-bot `git config user.email`, never falling back to the App `[bot]`
  address in `git-identity`, which GitHub rejects on merge), pins any mise-shim `gh` for draft promotion, and unsets
  `MISE_IGNORED_CONFIG_PATHS` and `MISE_TRUSTED_CONFIG_PATHS` immediately before `exec "${shipkit_bin}" pr ship`
  so `hk check --all` shims resolve project tools under `[settings].trusted_config_paths` (where
  `config.container.toml` repeats the base roots alongside `/workspace` and `/project`, and mise shares
  trust with linked worktrees).
- **Landing under minimal helper env:** `unix/home/.local/bin/shipkit-land-gh` restores
  `MISE_DATA_DIR` from `/etc/profile.d/dotfiles-v2-env.sh` or `/opt/mise/installs` when
  `shipkit pr land`'s allowlisted helper environment omits it, and resolves `fnox` via `mise which`.
  The guest `gh` wrapper (git's credential helper, which also runs under that minimal env during
  `shipkit pr land`'s `git pull --ff-only`) restores it through
  `shipkit-land-gh --shipkit-land-print-mise-data-dir`, so `mise which` never falls back to the read-only
  `~/.local/share/mise`, and `tasks/pr/land-post` restores it the same way before its own `mise` calls.
  `mise run pr:land` puts `$MISE_DATA_DIR/command-wrappers/bin` first on `PATH` and shipkit keeps that `PATH`, so there a
  bare `gh` is a mise symlink that fails before the wrapper script runs: the managed git config names the helper by
  path, and the hk steps `credential-helper-path` and `wrapper-name-callers` keep helpers and shipkit hooks from
  calling a `[wrappers.*]` name bare. The `guest-ship-route` deep check runs the land's fetch, a
  `git credential fill` and a name lookup through `mise exec` under shipkit's landing allowlist in every guest
  (`land_fetch`, `git_credential`, `land_names`); hk `route-check-activation` fails if it stops doing so.
  `mise run doctor:guest-ship-route --git-config <file>` proves an unmerged git config against the live guests.
  The Tart VM keeps mise's default data directory, so losing `MISE_DATA_DIR` changes nothing there
  (shipkit issue 23: keeping `MISE_DATA_DIR` in shipkit's allowlist would make these workarounds redundant).
  On a host, the helper selects `[leases.gh-<repo>]` from `~/.config/fnox/agents.toml` by GitHub origin.
  Its temporary fnox rule allows only `/graphql` and `/repos/ray-manaloto/<repo>` for that repository.
  Both guest profiles import `unix/home/.config/fnox/land/guest-proxy.toml`, which lists those paths
  for all declared leases (`config-hygiene`). The mounted lease still covers just one repository.
  The offline `guest-lease-permissions` check requires a matching lease for each project in `guest-ports.json`.
- **Verification:** `mise -C mise/doctor doctor project` runs `guest-ship-route` across every
  registered `dotfiles-v2` and `proj-*` container on `pc` (`launcher`, `tools`, `gh_wrapper`, `gh`,
  `lease_repo`, non-bot `@users.noreply.github.com` `git user.email` `identity`, `settings`, `land`, mounted `lease_sidecar`, and
  assigned `gh-<repo>` write permissions in `unix/home/.config/fnox/agents.toml`).
- **Review-thread replies:** a guest lead answers a review thread or comments on an issue in its own repository with
  `~/.local/bin/dotfiles-sanctioned gh:reply --pr N --comment-id ID --body-file F` (or `--issue N`); the repository is
  the checkout's `origin` (or `--repo ray-manaloto/<name>`), and the guest App-lease `gh` posts it. The end state is
  `shipkit pr reply`.
- **Merging:** The lead runs `dotfiles-sanctioned --slot pr:finish` in the PR's linked worktree to merge,
  record the learn review and run the project's `pr:land`. The mounted App lease authenticates the merge request.
  On branches without a merge queue, `pr:finish` passes the owner's noreply address
  as `--author-email` (D147). GitHub may reject this form for the App.
  [Scratch #9](https://github.com/ray-manaloto/runner-proof-scratch/pull/9) confirmed the App can merge through a queue.
  An earlier guest attempt on cpp-core#42 used the configured Git email and failed with
  `GraphQL: Invalid email address (mergePullRequest)`. [#1141](https://github.com/ray-manaloto/dotfiles-v2/issues/1141#issuecomment-7897693660)
  tracks verification of the non-queue form. Record any refusal there.
  For a remote worktree add `--guest proj-<repo>` (see [Finishing a PR](shipping/pr-finish.md)).

## First-run trust and onboarding in a guest

A recreated guest starts Claude and Codex without anyone at the keyboard. On Claude Code 2.1.337 a fresh
state file stops at the theme picker, then at the folder-trust prompt, which defaults to "No, exit". Two keys skip
both, and `theme` is not needed (first runs captured in a scratch copy of a guest's Claude state):

- `hasCompletedOnboarding: true`, rendered from `assets/claude/onboarding.json` on every target;
- `projects["/project"].hasTrustDialogAccepted: true`, written by `host:trust`, because `/project` is a trust
  root (`MISE_TRUSTED_CONFIG_PATHS` in docker/ubuntu/Dockerfile and the profile.d file). `container:up` and
  `container:sync` also append `/project` before `host:trust`, because the image `ENV` is set only at image
  build, so a guest on an older image gets the trust at its next sync. The cost: a trust root also lets mise load
  `/project`'s own `mise.toml` (its `[env]`, hooks and tasks) without asking, so whoever can change that checkout,
  including a branch an agent checks out, runs code in the guest. `/project` is only ever a clone of the guest's own
  `ray-manaloto/<repo>` (bring-up refuses any other origin), the guest exists to build and test that repo, and its
  agents already run its code; no path outside `/project` is added. The owner accepted this as D130.

The image sets `CLAUDE_CONFIG_DIR=/home/dev/.claude`, so guest Claude reads `~/.claude/.claude.json` and ignores
`~/.claude.json`. The container config renders the onboarding flag and the MCP servers into that file.
It stays because `~/.claude` is the persistent volume and `~/.claude.json` sits outside it, in the container layer a
recreate discards; Claude Code's own development-container guide sets `CLAUDE_CONFIG_DIR` to the volume path for this
reason (code.claude.com/docs/en/devcontainer). A symlink `~/.claude.json -> .claude/.claude.json` would persist it without the variable (Claude Code
2.1.353 writes through a one-level link and keeps it), but `mise dot apply` refuses to merge into a symlinked target
(mise 2026.12.14: "target is a symlink; replace it with a copy of the real file before merging"), and every target merges
the `~/.claude.json/*` entries in `config.toml` (checked in a throwaway guest container, #1176). <!-- env-policy: ok the volume layout is a mechanism; probe:hermetic and its doctor row are the one check -->
So a probe that overrides only `HOME` still writes the live volume in a guest, and on any target where the caller set
`XDG_*`, `CODEX_HOME` or a `MISE_*` dir. Run probes with `mise run probe:hermetic -- <cmd>`: it starts the command under
`env -i` with HOME, every XDG base dir, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `TMPDIR` and the mise dirs in one scratch
dir, and exits 70 when a listed live file changed. The `probe-hermetic` doctor row runs its canary on every target, and
the dcg pack `custom.probe_hermetic` refuses a bare `HOME=` override in Claude, Codex and agy.

- **Call it exactly like that**, from any folder. Claude's rules refuse `mise -C <dir> run`, `mise run -q`, `mise r` and
  `mise probe:hermetic`, even around a harmless command. To run in a certain folder:
  `mise run probe:hermetic --cwd <dir> -- <cmd>`.
- **Right after `--`** Claude's rules refuse a full path, `mise x`, `mise exec`, `git`, `gh`, `fnox`, `doppler` and
  wrappers such as `env`, `timeout`, `nice` or `sudo`. Run a script by its path with `-- bash <path>`, use the task's own
  `--timeout <seconds>`, and set a variable inside: `-- sh -c 'NAME=value <cmd>'`.
- **It is no sandbox.** The command runs as the same user and can read any file whose full path it knows, real sign-in
  files included. It gets no ssh agent and no `gh` login, but a direct `ssh` still uses the live `~/.ssh`. It guards
  against accidents, not against hostile code.
- `--pass GH_TOKEN` hands the command that token, and it can use it as freely as any command in the calling shell. Pass a
  token only to a command you would trust with it.
- **Exit 0 does not prove that an installer left live state alone.** The guest's `/etc` login files and `/etc/zsh/zshenv`
  export the live values again, so the scratch home has a `.profile`, `.bashrc`, `.zshenv` and `.zprofile` that restore
  the scratch ones. That holds only while a shell reads those files; one that skips them gets the live folders and the
  guest's sign-ins back. A login bash does so once the command has created `.bash_profile` or `.bash_login`, and every
  zsh once it has replaced `.zshenv`. A new skill or mise tool written that way ends with exit 70, but a write to a live
  file that is not listed ends with exit 0 and goes unnoticed (#1187).

Every sync path (`container:up`, `container:sync`, `pc:sync`, `vm:up`, `vm:sync` and `pr:land` on the Mac host) runs
`host:trust` and then `codex:hook-trust --repair --managed-plugins-only` (D37, D103). The repair trusts managed
Codex plugin hooks and repo-declared user hooks in `hooks.json`. Other modified or untrusted hooks require
explicit review. On pc and in the guests, `mise deps` prepares the checkout's Python environment before
the offline repair, including on first boot.

The `guest-harness-trust` deep doctor check (`mise -C mise/doctor doctor project`, macOS host) fails for any
registered `proj-*` guest that lacks the onboarding flag or `/project` trust in `$CLAUDE_CONFIG_DIR/.claude.json`,
or whose `host:trust --check` or `codex:hook-trust --check` fails. It also fails when no guest is registered.

### First launch with no interstitial prompt, and the one human step

A fresh guest's first `claude` reaches the REPL with nothing to click once the managed config and `host:trust` have
run: onboarding done (`hasCompletedOnboarding`), `/project` trusted, `tui: "fullscreen"` (D126, which also ends the
fullscreen upsell). `mise run container:firstrun-probe
[--ref <ref>]` proves it with guest home state untouched: it applies the ref's `unix/home` and `host:trust` into a scratch
HOME inside the guest, runs the trust step and both launches in a disposable project fixture (a fileless git repo with an owner-style origin, in
the scratch dir, never the real `/project`, so its `.claude` settings, hooks and MCP config are not loaded), launches
the guest's native claude twice with `env -i`, a scratch `CLAUDE_CONFIG_DIR` and
`SHELL=/bin/sh` (the guest's `~/.zshenv` would otherwise point it back at live state), and exits non-zero when a launch
stops at the theme picker, the trust prompt or the fullscreen upsell, or when the managed config fails to apply.
`--ref origin/main` is the red run. The probe executes code inside the live guest (the guest script and the
`--ref` config's tasks); the scratch HOME isolates home state but not the mounted volumes, so
only this checkout's own history runs (the same trust as running the task itself): the guest script always comes from this checkout's committed `HEAD` (read with `git
show`, never the working tree), and `--ref` must be a commit already in `HEAD`'s history. The probe prints
`driver=<sha> config=<sha>` so a red and a green run can be compared. A launch that exits with any status other than 0 or the capture timeout is red. Each run uploads its own archive (`mktemp` in the guest) and works in its own
owner-only scratch dir (`umask 077`, `mktemp -d`); both are removed on exit, the scratch dir kept only with `--keep`,
so concurrent probes never share state. It cannot log in, so it does not cover the MCP sign-in notice (the
`guest-mcp-auth` check does) or the autocompact offer (not proven; D149 removed the pin that was meant to hide it).

What stays human, once per guest, kept on the guest's `-claude` volume (survives a recreate):

1. `mise run container:rc` prints the full-scope `claude auth login` step when it is missing (Remote Control rejects
   the long-lived token).
2. Each OAuth MCP server (`plugin:coderabbit:coderabbit`, `plugin:graphify:graphify`) needs `claude mcp login
   "<server>" --no-browser` in the guest (D128). The host keeps its tokens in the macOS Keychain and a login is never
   copied into a guest, so the guest's `.credentials.json` holds only stub `mcpOAuth` entries. `container:rc` prints
   every server still needing it, and the `guest-mcp-auth` doctor check
   (`mise run doctor:guest-mcp-auth [--guest proj-<repo>]`) fails until each holds an access token.

## Entering a project guest

From the Mac host (or any machine with the repo and Docker over SSH to pc):

```sh
mise run container:shell --project ray-manaloto/agent-pipelines            # interactive login shell in /project
mise run container:shell --project ray-manaloto/agent-pipelines 'gh pr list'
```

That is `docker exec -it proj-<repo> bash -lc 'cd /project && exec bash -il'` on pc. With a command,
`container:shell` also allocates a TTY whenever its own stdin and stdout are terminals, so interactive programs
(`claude`, `htop`) work; piped use stays non-TTY. Over Tailscale SSH, as `dev`: `ssh dev@proj-<repo>-pc`, then
`cd /project`.

A recreated guest has new Tailscale SSH host keys. `container:up --project` then runs `container:hostkey`, which reads
the guest's own host key (`ssh-keygen -y` through `docker exec`) and replaces the stale `proj-<repo>-pc` line in
`~/.ssh/known_hosts`. Without a recreate, a key that differs from the one on file is refused, never replaced. Run it by
hand with `mise run container:hostkey --project ray-manaloto/<repo> [--recreated]`.

### Launching a guest agent the Claude app and other sessions can reach

```sh
mise run container:rc --project ray-manaloto/<repo> [--name <tab>] ['first prompt']
```

starts the guest's Claude as `claude --name <tab> --remote-control <tab>` (default name `<repo>-claude`) in a TTY. It
registers with Remote Control: the owner's Claude app lists it, and other Claude sessions reach it with `SendMessage`
by that name. Open a watched agent as a Herdr tab running this task, through the launcher (owner ruling 2026-12-18; every Claude session
on the host may run it, and the launcher validates the arguments and runs main's pinned copy, never the caller's checkout):

```sh
~/.local/bin/dotfiles-sanctioned container:project-lead-tab <repo> [--name <tab>] [--space <id>]
```

It is the same as the hand-built tab below, which still goes through the auto-mode classifier:

```sh
herdr-app do tab.new --space <id> --name <tab> --folder <worktree> --argv '["mise", "run", "container:rc", "--project", "ray-manaloto/<repo>", "--name", "<tab>"]'
```

To rebuild a project guest from `main` without asking, run `~/.local/bin/dotfiles-sanctioned container:project-up <repo>`; it runs
`container:up --host pc --project ray-manaloto/<repo> --ref main` from the pinned copy and refuses `dotfiles-v2` and every other flag.
Both launcher commands run only after the change merges and the installed launcher updates.

Hand-rolled `docker exec ... claude` or `ssh ... claude` launches skip `--remote-control`, cannot be reached, and are
unsupported. `mise run doctor:guest-agent-rc` (the `guest-agent-rc` doctor row) lists each guest's live agents and
fails on one that runs without `--remote-control` or holds no Remote Control bridge.

The Tart VM has the same launcher, `mise run vm:rc [--name <name>] ['first prompt']` (default name `vm-claude`;
`--dry-run` prints the command). It shares its logic with `container:rc` (`tasks/lib/guest-rc.sh`) and the
`guest-agent-rc` row and the `ready:table` reach cell cover the VM too.

Remote Control needs a full-scope claude.ai login. The guest's `claude` wrapper injects the long-lived
`CLAUDE_CODE_OAUTH_TOKEN`, which Claude limits to inference, so the launcher runs the native `~/.local/bin/claude` with
that token removed from the environment. Credentials are never copied into a guest. The login is a human-only step,
once per guest, stored on the guest's `-claude` volume (it survives a recreate); `container:rc` prints it and exits 2
while it is missing (`vm:rc` prints the same step for the VM, run through `mise run vm:shell --tty`):

```sh
mise run container:shell -p ray-manaloto/<repo> 'env -u CLAUDE_CODE_OAUTH_TOKEN ~/.local/bin/claude auth login'
```

## C++26 readiness (D45)

Every new project is a C++26 project, and a project guest is ready only when all of these pass inside it,
as `dev` (the guest `proj-<repo>`, project `ray-manaloto/<repo>`):

1. **Toolchain certification and shipkit acceptance.** From the Mac host, with a shipkit checkout:

   ```sh
   mise run cpp:cert --target pc --container proj-agent-pipelines --shipkit ~/dev/github/ray-manaloto/shipkit
   ```

   It runs the cpp-cert probes in the running guest, then the shipkit C++26 preset build and ctest.

2. **Reflection (clang-p2996):** `mise run container:shell --project ray-manaloto/agent-pipelines 'mise -C /workspace run cpp:reflection'`.

3. **The project's own checks** in `/project`:
   `mise run container:shell --project ray-manaloto/agent-pipelines 'hk check --all'` and then, whatever it returned, `... 'mise doctor project'` (`cpp:guest-accept` runs both and reports each).

4. **An agent builds and tests it.** A headless Claude on subscription auth (never `--bare`) in a git
   throwaway worktree of `/project`. The task independently builds the same commit in a second clean
   worktree. Both CTest reports must record the same executed tests, with at least one pass and no
   failures or errors. Both worktrees are removed afterwards.

   ```sh
   # Replace project-preset with a configure preset from /project/CMakePresets.json.
   mise run container:shell --project ray-manaloto/agent-pipelines 'mise -C /workspace run cpp:ready --preset project-preset'
   ```

A guest that fails any step is not ready for agents; fix the project or the environment in dotfiles-v2.

`cpp:guest-accept` runs the whole contract in one command from the Mac host: `container:sync` of the
guest to the tip of `--ref` (default `main`; pin a commit with `--sha`), then steps 1 to 4. It runs every check even after one fails, prints
one `PASS`/`FAIL` line per step and exits 1 unless all pass (a failed sync stops before the checks).
`--no-sync` checks the guest as it is and refuses `--sha`.

```sh
MAIN_SHA="$(git -C ~/dev/github/ray-manaloto/dotfiles-v2 rev-parse origin/main)"
mise run cpp:guest-accept --project ray-manaloto/agent-pipelines --preset project-preset \
  --shipkit ~/dev/github/ray-manaloto/shipkit --ref main --sha "$MAIN_SHA"
```

### Scoreboard: `mise run ready:table`

`mise run ready:table` (`--json` for the `ReadyTableResponse`) shows, for mac, pc, vm, ctr-pc, ctr-mac and every running
`proj-<repo>` guest, four conditions from live read-only probes: (a) D45 C++26 readiness, (b) `mise doctor project` has
no failure, `claude-permission-drift` passes and each guest passes `gh-pr-finish-auth` with its GitHub App lease,
(c) an agent can ship through `dotfiles-sanctioned pr:ship`
(launcher, mise, git, a passing `git-hooks-effective` check, the credential route, and for guests the G32-0 `guest-ship-route` check), (d) a Claude
remote-control session is registered. It exits 1 unless every cell is green. The deep `guest-ship-route` doctor check behind (c) runs by default; `--no-deep` skips it and guest (c) cells then read `missing`. A repo with no
`/project/CMakePresets.json` reads `exempt` for (a). A target without a `/project` (see GLOSSARY) reads (a) from
`cpp:smoke` (D119, definition A of the C++-ready target): the same task there runs `cpp:reflection`,
then compiles and runs a tiny C++26 program with the pinned clang-p2996 and again with GCC 16, and prints
`cpp:smoke: READY` only when every step passed. The full D45 sequence for a host or VM is definition B, the follow-up
L2-4. `mise run env:doctor` carries the same smoke as a warn-only row for mac-host, vm and every container; the pc host is a runtime host (drivers, Docker and runners for containers), so its (a), (c) and (d) cells read `n/a: runtime host` through `runtime_hosts` in `ready-table-policy.json` (D120); a `runtime ready` condition for it is a follow-up. ctr-mac
reads `held` and is never probed.

`git-hooks-effective` checks the current checkout and the guest roots `/project` and `/workspace` when present.
Pre-push uses `DOTFILES_DOCTOR_SCOPE=repo` to check just the current checkout. Each linked worktree runs its own
checks, so a broken hook in one worktree does not block another. To inspect all linked worktrees as well, run
`bash ~/.config/mise/lib/git-hooks-effective.sh --all-worktrees` manually. To limit either mode to specific
repositories, append their checkout paths.

Cell (a) never builds: it reads the receipt `mise run ready:table --refresh <target>` stores after running
`cpp:guest-accept` in a `proj-<repo>` guest, or `cpp:smoke` in mac, vm or ctr-pc (stale when the guest's `/project`
HEAD moved, or the smoke inputs moved or have uncommitted edits, or the receipt is older than `max_receipt_age_hours`).
The smoke receipt is keyed to a content hash of the inputs that decide it (`INPUT_PATHS` in `tasks/py/ready_table.py`:
`tasks/cpp`, `docker/ubuntu/Dockerfile`, the toolchain pins and locks, `conf.d`, the receipt schema), not to the
checkout HEAD, so a merge that touches none of them keeps it valid.
`sync:all` runs `ready:table --refresh-if-changed <target>` for each synced mac, vm and ctr-pc, which re-runs the smoke
only when that hash (or the caller's script provenance, or the receipt age) says the receipt no longer covers the
target; no human refresh step. Automatic refresh requires an executable `.venv/bin/python` in the checkout or its
shared main checkout; without one, `sync:all` still succeeds and logs that refresh was skipped (run `mise deps uv` and
rerun `sync:all`). It skips when either the caller or target checkout has uncommitted edits in its smoke
inputs or is not at the target's inputs (that smoke could not yield a receipt that counts), retries a receipt that
recorded a failure, and leaves a held target alone. Environment drift outside the hashed inputs (Homebrew, the SDK) is
bounded only by `max_receipt_age_hours`. Install the toolchain through `sync:all`, never by hand. The `cpp-ready-table` doctor row reads the last stored table and warns; set `doctor_mode` to
`fail` in `unix/home/.config/mise/assets/ready-table-policy.json` to make it fail.

In a project guest, `cpp:cert`'s B2 probe counts a mise shim as active when `mise which` resolves it in
the home directory or in the `/project` checkout, so a tool the project still pins is not stray.
New tools are declared in dotfiles-v2, not in the project (D205).
The GCC and Clang C/C++ drivers (`cc`, `c++`, `gcc`, `g++`, `cpp`, `clang`, `clang++`, `clang-cl`, with any
target prefix or version suffix) never qualify, so a project cannot pin an extra GCC or LLVM driver past B2.

## Tart VM capacity and side-by-side upgrades

On a fresh clone, `vm:up` pins the Cirrus macOS/Xcode 27.3 image by digest, disables
auto-prune (`TART_NO_AUTO_PRUNE=1`), clones into `<name>-provisioning`, writes the
`.dotfiles-base-pending` marker, sets the disk to 192 GB (`tart set --disk-size 192`),
and renames it to `<name>` before first boot. Existing VMs skip sizing and cleanup.

On that first boot, `tasks/py/vm_provision.py` waits up to 120 seconds for the guest's
`tart-guest-daemon` to expand the Data APFS container to at least 186 GB while keeping
the trailing `Apple_APFS_Recovery` partition intact (never delete Recovery). It then
removes the base image's undeclared `~/flutter`, `~/android-sdk` and `~/.rbenv` trees
and the two exact Android and Flutter PATH entries in `~/.zprofile`/`~/.profile`, and
`vm:up` clears `.dotfiles-base-pending`. An interrupted clone stays under
`<name>-provisioning` or retains `.dotfiles-base-pending` so a retry never replays
deletion on an existing VM.

`vm:up` and `vm:sync` read the pc Hub's client settings over SSH from the Mac and install them in the
selected guest before bootstrap generates its AgentsView skill. If pc is unavailable, `vm:up` stops.
`vm:sync` warns and continues, so a pc outage does not hold up the other targets. To refresh just the
client files, run `mise run hub:sync-clients --target vm --vm-name <name>` on the Mac.

Bootstrap starts the Pitchfork supervisor. Its hourly maintenance and 04:41 disk reclaim jobs may
first fire after setup finishes. `vm:up` runs `maintenance:daily --scheduled` with its usual due check.
It also runs `host:reclaim --scheduled --enforce-cap` when the local log has no record of an
applying run. Previews do not count. `maintenance:daily --check` verifies both results.
`vm:sync` leaves the schedule alone.

To stage a replacement VM without touching `dotfiles-v2-macos`, pass a second name:

```sh
mise run vm:up --name dotfiles-v2-macos-27 --ref main
mise run vm:shell --name dotfiles-v2-macos-27 'sw_vers && xcodebuild -version && mise doctor project'
```

`vm:up`, `vm:sync`, `vm:shell` and `vm:stop` accept `--name`. Non-default names default
to their own Tailscale hostname (`--hostname` overrides it), get their own read-only
`agent-secrets/<name>` lease folder refreshed by the host's `dev.mise.agents-secrets`
LaunchAgent, keep guest LaunchAgents and `[dotfiles]` sync isolated inside that VM, and
stay untouched by `sync:all` and `host:reclaim` (`fleet-drift` warns that the extra VM
is undeclared until cutover). In the old guest, run
`/opt/homebrew/bin/tailscale --socket="$HOME/.local/state/tailscale/tailscaled.sock" logout`
and confirm `status --json` on the same socket reports `NeedsLogin`. Then stop both VMs, delete the old VM (or
rename it aside if keeping a temporary rollback copy), rename the new VM to
`dotfiles-v2-macos`, run `mise run vm:up --ref main` to attach the canonical share and
Tailscale hostname `dotfiles-v2-vm`, and unregister the temporary secret folder.
`vm:up` waits up to 30 seconds for the hostname and first MagicDNS label to agree with the
requested name. If the label has a numeric suffix, sign out the node still holding the name.

## Starting a new project

Owner-only steps, once per repository:

1. Create the repository on GitHub with a first commit on its `main` (`gh repo create ... --add-readme`).
   If it exists already but is empty, create that commit on GitHub, run `git fetch origin`, and rebase
   the branch onto `origin/main`. If the base branch has another name, set `[ship] base_branch` in
   `.shipkit.toml` and commit it.
2. Add it to the `ray-manaloto-agents` GitHub App installation (Settings → GitHub Apps → Configure →
   Repository access).
3. Doppler: nothing new when the guest needs only the App token and the Claude login, which every guest
   gets from `agent-containers/prd`. A project that needs its own secrets adds them there with
   `secret:set --owner` (see [secrets.md](secrets.md#owner-only-steps)).

Agent steps:

1. Add `[leases.gh-<repo>]` (and its `.permissions` table) to `unix/home/.config/fnox/agents.toml`,
   `/repos/ray-manaloto/<repo>` to `unix/home/.config/fnox/land/guest-proxy.toml`, and the
   next free port pair for `proj-<repo>` to `docker/ubuntu/guest-ports.json` (plus any `tcp` service port and a
   `docker/ubuntu/guest-state.json` entry when the project keeps host-backed state). Ship them together, then
   `mise run pc:sync` so pc's copy has them.
2. `mise run container:up --project ray-manaloto/agent-pipelines`.
3. Enter with `mise run container:shell --project ray-manaloto/agent-pipelines`.

## Removing a project guest

```sh
mise run container:down --project ray-manaloto/agent-pipelines --yes            # container and token folder
```

Named volumes survive teardown. Passing `--volumes` stops before changing the guest or its registration.
Docker deletes local volumes by name and provides no way to require a matching ownership label at deletion time.

Older project guests may keep agy data in the container's writable layer. A mount-layout mismatch
stops bring-up and teardown. Preserve that guest and migrate its state before replacing it.

`container:up` labels the container and each volume it creates `io.dotfiles-v2.project=<owner/repo>`
(lowercased). It refuses to start, replace or attach a same-named container or volume that carries another
label, and it never runs git on the host against files a guest can write: the guest's dotfiles-v2
checkout lives in its workspace volume and is cloned or updated by a throwaway container of the new image.
`container:up` and `container:down` for one project hold the same lock on pc. `container:down` removes only
objects with that label, by the container ID it checked, and unregisters the token folder only when it is
registered for the same repository. A Docker or SSH error, or a same-named object it may not remove, makes
it exit non-zero and name what was left.

## Parity classes (D103)

An agent's rules, privileges, workflows, tools and review policies are the same on the Mac host, pc, a
container and the VM. `env-policy-language` fails on environment-keyed policy in agent docs today. G32's `harness-parity` (not yet landed) is to fail on the
settings, plugin, hook, ship-route, review-route and auth-class classes below unless the difference is a reviewed mechanism with
one owner and one check.

| Class | Diverges when | Reviewed mechanism (owner) |
|---|---|---|
| Permissions | a Claude, Codex or agy permission or sandbox setting differs by environment | none |
| Plugins | the loaded plugin set or `CLAUDE_CODE_PLUGIN_DIRS` differs | none |
| Hooks | a hook (for example dcg `PreSkillShellCommand`) runs in one environment only | none |
| MCP | the MCP server set differs | none |
| Ship route | an environment lacks `pr:ship` or the READY stop, or has its own merge rule | none |
| Review route | the review gate or reviewer differs by environment or repository | none |
| Auth class | the login kind differs | guest Claude token mount and the GitHub App lease (`unix/home/.config/agent-secrets/bin/`) |
| Limits | a numeric cap differs | subagent cap 16 on the Mac host, 20 elsewhere (D86) |
| UI | terminal or notification settings differ | `assets/claude/ui-mac.json` (Mac GUI terminal) |
| Agent docs | policy keyed to an environment | `env-policy: ok <reason>` marker, checked by `env-policy-language` |
