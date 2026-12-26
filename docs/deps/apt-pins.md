# apt pins

Pins must stay exact — `"apt:<pkg>" = "<version>"` (or per-arch inline tables below) — under
`[bootstrap.packages]` in a `config.container*.toml` file.

- LLVM 23 (clang, clang-tidy, clang-format, clangd, lld, lldb, llvm-*, bolt, libc++,
  compiler-rt, libomp) is not an apt pin any more. `apt.llvm.org` keeps only the
  newest build of a suite, so exact pins expired in about a day and broke image
  builds until the daily bump landed. The Dockerfile `llvm-tarball` stage installs
  the official `llvmorg-<version>` release tarball to `/usr/lib/llvm-23` with
  `mise install --locked` from [`docker/ubuntu/llvm/`](../../docker/ubuntu/llvm/mise.toml):
  the tool `github:llvm/llvm-project`, whose `mise.lock` records each platform's
  URL, sha256 and GitHub attestation. A release never disappears, so the lock does
  not expire. The `llvm` mise upgrade group ([upgrade-prs.md](upgrade-prs.md))
  relocks it when a new `23.x` release appears (never auto-merged), and a
  mismatched digest fails the image build. The pc-cuda-only `offload-runtimes`
  stage installs the same release and its source (`llvm-src`, the matching
  `llvm-project-<version>.src.tar.xz`) from the same lock.
- C++ compiler lanes (every project container): (1) GCC 16 with P2996 (primary,
  `g++-16`); (2) the pinned `clang-p2996` packslip tool (Bloomberg LLVM 21 fork:
  reflection, IWYU, flang), reached through `mise run cpp:reflection` (run it from the
  dotfiles checkout, or `mise -C <checkout> run cpp:reflection`) or by full path with
  `"$(mise which --tool packslip:github.com/ray-manaloto/toolchains/clang-p2996 clang++)"`;
  (3) official LLVM 23 plus libc++, which owns the unversioned `clang`, `clang++`,
  `clangd`, `clang-tidy`, `clang-format` and `lldb` names (`/usr/lib/llvm-23/bin`).
  The packslip archive lists unversioned bin names, which a consumer cannot rename, so
  two native controls in `config.container.toml` keep LLVM 23 in front. `shims.exclude`
  keeps the p2996 shims for `clang`, `clang++`, `clang-format`, `clang-tidy`, `clangd`,
  `lldb`, `lldb-dap`, `llvm-bolt` and `opt` out of `/opt/mise/shims` (shim-only shells
  such as non-login SSH and agents). `env._.path` puts `/usr/lib/llvm-23/bin` ahead of
  tool bin dirs for `mise activate`, `mise x` and `mise run` (the macOS config uses the
  same ordering for Homebrew LLVM). mise still installs the tool, and its unique
  `include-what-you-use`, `flang` and `mlir-opt` shims remain. A container that already
  has the old shims needs `mise reshim` as `dev` (a fresh image or `container:sync`
  regenerates them). The Mac host and Tart VM are unchanged: their shims stay, because a
  shim-only shell there has no Homebrew LLVM on `PATH`.
  `cpp:cert` probes B2 (including the `mise x` ordering), C1, C4, E2 and H2 catch a
  regression.
- Ubuntu archive pins move only through `deps:apt-pin` (below); no mise upgrade group
  reads the Ubuntu archive.
- Ubuntu image tags stay `NN.MM`; the `docker` mise upgrade group refreshes the digest of
  the current release. A new Ubuntu release (`27.04`) is a manual change, because it needs
  re-pinned apt packages.

## Bump paths and `deps:apt-pin`

- **Ubuntu archive (`stonking`)**: **`mise run deps:apt-pin`** is the bump
  path. The `apt` upgrade group runs it every day (see "Daily update" below).
  Ubuntu pins must keep moving together with `APT::Snapshot` (a pin the snapshot
  does not serve is reported `unavailable` by `--check`).
- **How `deps:apt-pin` works (direct resolver, the default)**: it reads the
  `InRelease` and `Packages.xz` indexes of the Ubuntu archive (`stonking`,
  `-updates`, `-security`; `main` and `universe`), for both `amd64` and `arm64`,
  over https only. Every index is verified against the `InRelease` checksum
  (SHA512 for Ubuntu) and size. The resolver still understands an optional
  `[bootstrap.apt.sources.llvm]` source (the `llvm` group); no config declares one now. It picks
  the newest version by dpkg ordering, never moves a pin backwards (unless
  `--allow-downgrade`), and rewrites only the pin versions. Every `InRelease` is
  first verified with `gpgv` against the pinned keyring (`ubuntu-keyring` for
  Ubuntu, the fingerprint-checked `signed-by` key for llvm; override paths with
  `DEPS_APT_PIN_KEYRING_UBUNTU` and `_LLVM`) and refused when unsigned, tampered or
  signed by another key; `Release` is never used. Ubuntu pins move
  only on an unfiltered run, together with the snapshot, so `--package` refuses to bump
  them and `--file` skips them. `--fail-on gone`, `--group` and
  `--max-snapshot-age` need the direct resolver. A group with any
  refusal changes nothing, and an unreadable source refuses only its own group.
  `--group llvm|ubuntu` limits a run to one group; `--indexes <dir>` reads
  `<dir>/{ubuntu,ubuntu-snapshot,llvm}` instead of the network (test vectors, or an
  extracted OCI mirror: each architecture's `ubuntu/<id>` tree must be reachable as both
  `<dir>/ubuntu` and `<dir>/ubuntu-snapshot`, which `--check` reads for the snapshot
  view; the reader requires amd64 *and* arm64 indexes, so combine the two per-arch
  layers). For a
  `file:` base it falls through the
  `Packages` names its `InRelease` lists (`.xz` first) to the first one the tree
  actually holds: the mirror keeps what the snapshot served (`Packages.gz`), not
  every compression the `InRelease` names.
  `--resolver container` keeps the older path (`apt-cache policy` inside
  throwaway `-e container=docker` containers); it never moves the snapshot.
- **`APT::Snapshot` is the single source of truth**: the snapshot ID lives only in
  [`apt-snapshot.conf`](../../unix/home/.config/mise/assets/container/apt-snapshot.conf),
  applied to `/etc/apt/apt.conf.d/50-snapshot` by `mise bootstrap` in both image
  phases, and apt fetches the Ubuntu pins from `https://snapshot.ubuntu.com/ubuntu/<id>/`.
  A full, unfiltered `deps:apt-pin` run that changes at least one Ubuntu pin moves
  the ID forward, in the same commit, to the newest Ubuntu release file `Date` it
  read the new pins from. With `--max-snapshot-age <days>` it also moves an ID older
  than that when no pin changes. It never moves backwards, and a partial or llvm-only run
  never moves it. `--check` judges Ubuntu pins against the snapshot that serves
  them and reports `unavailable` when a pinned version is not in it
  (`--fail-on gone` fails only on that). With `DOTFILES_APT_CACHE`
  (`http://100.123.126.7:3142`, the pc cache: its tailnet address, never the `pc` alias's
  MagicDNS name, which resolves on a host shell but not inside a Docker build network
  namespace;
  [`tasks/lib/apt-cache.sh`](../../tasks/lib/apt-cache.sh) probes the address and never
  passes an unreachable cache; `apt-sources.sh` probes it again inside the build and
  keeps the snapshot base when the builder cannot reach it),
  `config.ubuntu-cache.toml` remaps the snapshot hosts through
  `http://HTTPS///snapshot.ubuntu.com/...` (never the ID itself), and the image
  normalizes back to https at the end of the build.
- **Hermetic apt inputs (G26, [D87](../decisions/decisions-log.md))**: image builds do not read
  snapshot.ubuntu.com. They install from the private apt mirror
  `ghcr.io/ray-manaloto/dotfiles-v2-apt-mirror:<APT::Snapshot>@sha256:<digest>`, pinned as
  `ARG APT_MIRROR_IMAGE` in [`docker/ubuntu/Dockerfile`](../../docker/ubuntu/Dockerfile). For each
  architecture it holds the snapshot's verbatim signed `InRelease` files, the indexes they list, and
  every `.deb` the build installs, laid out like the snapshot. Each apt `RUN` (llvm-tarball, phase
  1a-cpp, phase 1a-base) bind-mounts it at `/mirror`.
  [`apt-sources.sh`](../../unix/home/.config/mise/assets/container/apt-sources.sh) then replaces
  `ubuntu.sources` with one stanza with `Snapshot: no`. Its base is
  `file:/mirror/ubuntu/<id>/` (mirror), else `http://HTTPS///snapshot.ubuntu.com/ubuntu/<id>/`
  (`DOTFILES_APT_CACHE` set and reachable from the build, pc), else
  `https://snapshot.ubuntu.com/ubuntu/<id>/`. The script refuses
  any other apt source, and fails unless `apt-get --print-uris update` lists only that base.
  Stock sources plus `APT::Snapshot` also fetched the live `archive.ubuntu.com` and
  `security.ubuntu.com` indexes on every update. Each phase ends with `apt-sources.sh --final`,
  so the image keeps the pinned https snapshot stanza for `apt-get` at run time. apt still checks
  the Ubuntu archive signature and every index and `.deb` checksum. A tampered `.deb`, index or
  `InRelease` in the mirror fails the build. A mirror for another snapshot ID or architecture
  fails too, and never falls back.
  - **Who pulls it**: the package is private. CI image builds pull it with `GITHUB_TOKEN`
    (`packages: read`). [`apt-mirror-image.sh`](../../docker/ubuntu/apt-mirror-image.sh) checks
    access first. With `--policy require` (this repository's CI) a missing mirror fails the build.
    With `--policy fallback` (fork pull requests, `container:up` without a ghcr.io login) it prints
    `scratch` and a warning, and the build installs from the pinned snapshot with the G19
    preflight and deadline. It never falls back to an unpinned archive.
  - **Publishing**: the [`apt-mirror`](../../.github/workflows/apt-mirror.yml) workflow (dispatch,
    or `workflow_call`) is the only reader of the snapshot. Per architecture,
    `mise run deps:apt-mirror capture --arch <arch> --out <dir>` builds
    [`docker/apt-mirror/Dockerfile`](../../docker/apt-mirror/Dockerfile). That build runs the
    image's real phase 1a installs, from the same digests and configs, against the snapshot, and
    keeps each downloaded `.deb`. `deps:apt-mirror verify` then accepts the tree only if every
    `InRelease` is signed by the Ubuntu archive key (gpgv), every index matches its `InRelease`
    checksum and size, and every `.deb` matches every index that lists it. Each `InRelease` must
    name its own directory's suite, be dated no later than the snapshot ID, and the newest must be
    within 14 days of it, so an older signed archive state cannot be replayed under a new ID. Any
    extra, unlisted or cross-arch file fails it, and so does any symlink, special file or empty
    directory. `verify` proves integrity, not completeness. A cold image build from the tree,
    with every Ubuntu host blocked, proves the tree holds every package the build needs. The publish job checks that the package is **private** before the push (a
    404 fails: a package first pushed by `GITHUB_TOKEN` from this public repository is created
    public). It pushes the multi-arch index, checks **private** again, and prints the
    `mise run deps:apt-mirror pin --digest <sha256:...>` line.
  - **Snapshot errors during a capture**: each downloading step resumes after HTTP 5xx answers,
    timeouts and connection failures ([`retry.sh`](../../docker/apt-mirror/retry.sh): up to 3
    retries after 2, 5 and 10 minutes). apt keeps every finished `.deb`, so a retry fetches only
    the missing ones. Any other failure, or the last attempt's, fails the capture.
  - **Local seed**: when the workflow cannot reach the snapshot, the owner can publish trees
    captured elsewhere (`capture` with `DOCKER_CONTEXT` set to a native host of that
    architecture) with
    `mise run deps:apt-mirror publish --amd64 <dir> --arm64 <dir>`. It runs the same verification,
    `Dockerfile.publish` and private-before-and-after checks as the workflow, and logs in to GHCR
    only inside a throwaway `DOCKER_CONFIG`, using `gh auth token` (it needs `write:packages`).
    `--dry-run` builds the index into a local OCI tar and prints its digest without pushing.
  - **Adding an apt package**: the mirror holds only the packages the image installed when it
    was captured. After adding a package to a phase config, republish the mirror (the same
    `APT::Snapshot` tag is replaced; only one publish runs at a time) and pin the new digest in
    the same pull request. Until then, CI's mirror build fails because it cannot find the
    package. Builds pin the digest, never the tag, so a republish changes nothing until a pull
    request pins it.
  - **Moving the snapshot by hand**: after `deps:apt-pin` moves `APT::Snapshot`, run the apt-mirror
    workflow on that branch and pin the printed digest in the same pull request (the daily
    update does both itself). The
    `apt-mirror-pin` doctor and hk check fails while the mirror tag differs from `APT::Snapshot`,
    while the digest is a placeholder, or while an apt `RUN` lacks the mount or `apt-sources.sh`.
    It also pins the whole `publish` job of apt-mirror.yml and ci.yml's mirror resolve step by a
    normalized sha256, so a change to either needs a review of the privacy checks and the
    fork-only fallback, then a new digest in `tasks/py/doctor_checks.py` (the error prints it).
    Two bumps do not change the digest (D154): the SHA and version comment of a pinned action, and
    the mise version under `jdx/mise-action`. The action name stays in the digest.
    The pc-cuda-only `offload-runtimes` stage inherits llvm-tarball's pinned snapshot source but
    does not use the mirror yet (G26b).
- **Snapshot outages fail early and clearly**: snapshot.ubuntu.com sometimes answers
  with 5xx for minutes. The shared `10-retries` apt.conf (and the `-o` flags on the
  Dockerfile's direct `apt-get` lines) sets `Acquire::Retries "8"` with exponential
  backoff capped at `Acquire::Retries::Delay::Maximum "60"` (about 3 minutes per
  index), and `APT::Update::Error-Mode "any"`. Without that mode apt only warns when
  an index still fails after its retries, and the install then reports the misleading
  `Unable to locate package`. Before each image phase's `mise bootstrap`,
  [`apt-snapshot-preflight.sh`](../../unix/home/.config/mise/assets/container/apt-snapshot-preflight.sh)
  probes the pinned suites' `InRelease` and the base suite's
  `main/binary-<arch>/Packages` index, then one small pool `.deb` named by that
  index, with the same retry budget, and stops with
  `snapshot.ubuntu.com <id> unavailable (HTTP NNN); retry later`. It never changes
  the pin or falls back to another mirror. It is skipped when the cache base was
  selected (`DOTFILES_APT_CACHE` set and reachable from the build), because the
  cache may still serve the files. The retries also cover each `.deb`
  download, so a degradation that starts mid-install (502/503 on `pool/`) is retried
  per package. Each phase 1a package bootstrap then runs under
  [`apt-snapshot-guard.sh`](../../unix/home/.config/mise/assets/container/apt-snapshot-guard.sh),
  a deadline (`DOTFILES_APT_DEADLINE`, default 1200 s; a healthy phase takes 1 to 3
  minutes) that turns a slow-but-up snapshot crawl or an exhausted `.deb` retry into
  `snapshot.ubuntu.com <id> unavailable (...); retry later`, and leaves any other
  install failure with its own message. `10-retries` stays in the image, so
  an `apt-get update` inside a running container also retries for minutes and then
  fails on any missing index instead of warning. The `cpp26-core` doctor check pins
  all of this.
- **Stale snapshots never pass silently**: a snapshot pin freezes Ubuntu security
  fixes until the date moves. The warn-only `apt-snapshot-age` doctor check warns
  after 7 days, and the last step of every `mise-upgrade` run fails after 14, with
  `deps:apt-pin --check --max-snapshot-age 14`.
  While the rolling `ci-health-canary` issue (such as #724) is open and the
  newest completed scheduled `snapshot-canary` run on `main` is at most 2 hours
  old (the workflow runs every 15 minutes) and concluded `failure` with a
  failed `probe` job (read with `gh`), the
  `--max-snapshot-age` guard only warns and records the exemption in the
  snapshot note: snapshot.ubuntu.com does not expire the pin, the pin cannot
  move while the service is down, and the deadline is this check, not the
  snapshot. The threshold itself does not change. A recovered canary (the
  issue can stay open through the first healthy rounds), a stopped canary
  (stale run), a manual red-case dispatch, an alert-only failure, any other
  conclusion, or an unreadable canary state keeps the failure (fail closed).
- **Daily update (#1421, D287)**: the `apt` group of [`mise upgrade --pr`](upgrade-prs.md) keeps the
  pins current without a person:
  1. It moves the pins and the snapshot in one pull request on `mise/upgrade-apt`. How often:
     `APT_EVERY_DAYS` in `tasks/py/mise_upgrade_policy.py` (default 1), counted from the snapshot
     date on `main`. No changed package means no pull request, unless the snapshot is older than
     12 days: then the date moves alone, before the 14-day check turns red.
  2. The `apt-mirror` job captures and publishes the mirror for exactly that commit (about an hour,
     during which the other groups wait), and `apt-digest` commits its digest. Its last line,
     `Mise-Upgrade-Fixup: mise/upgrade-apt`, marks the commit as part of the update for mise. Until
     then `apt-mirror-pin` is red. After a failed capture the next run tries again.
  3. A later run turns on auto-merge when the pull request changes nothing but Ubuntu pins, the
     snapshot and the mirror digest. It merges through the merge queue once the checks pass.
  - While the pull request is open, the group does not run, so it keeps its date and its digest. Tick
    its rebase box to redo it, for example after a conflict with `main` or a fix that landed there.
  - To hold an update back, turn its pull request into a draft. Closing it does not reject it: the next snapshot
    date makes it a new update to mise, which merges itself.
  - The issue `mise upgrade: failed checks` lists the pull request when it conflicts with `main`, is still open
    after 2 days, or is red 6 hours after it opened (it is red until its mirror exists), with the days it has been open.
    It also names a failed mirror job.
- **Per-arch skew & exact-pin guard**: matching candidates across both arches
  stay `"apt:<pkg>" = "<ver>"`; packages whose candidate differs by arch split
  into `"apt:<pkg>:amd64" = { version = "...", os = "linux/x64" }` and
  `"apt:<pkg>:arm64" = { version = "...", os = "linux/arm64" }` (and collapse
  back once versions align again).
  The `container-apt-pins` hk step and `mise doctor project` check fail if any
  `config.container*.toml` uses `"latest"` or any non-exact value.

```sh
mise run deps:apt-pin --check              # exit non-zero on drift or non-exact pins
mise run deps:apt-pin                      # update pins in place across amd64 & arm64
mise run deps:apt-pin --group ubuntu      # one group; moves APT::Snapshot with the Ubuntu pins
mise run deps:apt-pin --check --fail-on gone --max-snapshot-age 14  # the 14-day check
mise run deps:apt-pin --resolver container --no-cache  # older container path, bypass the pc apt cache
```
