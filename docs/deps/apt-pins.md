# apt pins

Pins must stay exact — `"apt:<pkg>" = "<version>"` (or per-arch inline tables below) — under
`[bootstrap.packages]` in a `config.container*.toml` file.

- LLVM 23 (clang, clang-tidy, clang-format, clangd, lld, lldb, llvm-*, bolt, libc++,
  compiler-rt, libomp) is not an apt pin any more. `apt.llvm.org` keeps only the
  newest build of a suite, so exact pins expired in about a day and broke image
  builds until the daily bump landed. The Dockerfile `llvm-tarball` stage installs
  the official `llvmorg-<version>` release tarball to `/usr/lib/llvm-23`, verified
  against a pinned sha256 per architecture (`LLVM_VER`, `LLVM_SHA256_AMD64`,
  `LLVM_SHA256_ARM64` in
  [`docker/ubuntu/Dockerfile`](../../docker/ubuntu/Dockerfile); the sha256 is the
  GitHub release asset digest). A release never disappears, so these pins do not
  expire. Renovate opens a non-automerged PR when a new `23.x` release appears;
  to land it, change the three `ARG`s together (the digests are on the release
  asset page). A mismatched digest fails the image build. The pc-cuda-only
  `offload-runtimes` stage reads the version, asset and sha256 from the
  tarball provenance marker and also pins `LLVM_SRC_SHA256` (digest of the
  matching `llvm-project-<version>.src.tar.xz` release asset): bump it in the
  same PR, with a fourth digest from the same release page.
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
- Ubuntu archive pins are skipped (`enabled: false` for the `deb` datasource) because
  the Ubuntu 26.10 archive `InRelease` is SHA512-only and the `deb` datasource
  cannot validate it yet
  ([renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)).
  Delete that package rule once the fix ships in the Renovate release in use.
- Ubuntu image tags stay `NN.MM`; a new Ubuntu release (`27.04`) opens a PR but is
  not automerged, because it needs re-pinned apt packages. Digest updates for the
  current release are automerged.

## Bump paths and `deps:apt-pin`

- **Ubuntu archive (`stonking`)**: Renovate skips Ubuntu archive lookups while
  [renovatebot/renovate#48216](https://github.com/renovatebot/renovate/pull/48216)
  (SHA512 `InRelease` support) is open, so **`mise run deps:apt-pin`** is the bump
  path, run daily by the [`apt-bump`](../../.github/workflows/apt-bump.yml) workflow
  (`check` job plus one bump pull request per group; now only `ubuntu`).
  Once `#48216` ships, remove the Ubuntu-disabled `packageRules` entry in
  [`.github/renovate.json5`](../../.github/renovate.json5) so Renovate can bump
  Ubuntu archive pins too. Ubuntu pins must keep moving together with
  `APT::Snapshot`, so a Renovate-only bump needs the same snapshot move (a pin
  the snapshot does not serve is reported `unavailable` by `--check`).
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
  `--max-snapshot-age` need the direct resolver (the age check needs `--check`). A group with any
  refusal changes nothing, and an unreadable source refuses only its own group.
  `--group llvm|ubuntu` limits a run to one group; `--indexes <dir>` reads
  `<dir>/{ubuntu,ubuntu-snapshot,llvm}` instead of the network (test vectors).
  `--resolver container` keeps the older path (`apt-cache policy` inside
  throwaway `-e container=docker` containers); it never moves the snapshot.
- **`APT::Snapshot` is the single source of truth**: the snapshot ID lives only in
  [`apt-snapshot.conf`](../../unix/home/.config/mise/assets/container/apt-snapshot.conf),
  applied to `/etc/apt/apt.conf.d/50-snapshot` by `mise bootstrap` in both image
  phases, and apt fetches the Ubuntu pins from `https://snapshot.ubuntu.com/ubuntu/<id>/`.
  A full, unfiltered `deps:apt-pin` run that changes at least one Ubuntu pin moves
  the ID forward, in the same commit, to the newest Ubuntu release file `Date` it
  read the new pins from. It never moves backwards, and a partial or llvm-only run
  never moves it. `--check` judges Ubuntu pins against the snapshot that serves
  them and reports `unavailable` when a pinned version is not in it
  (`--fail-on gone` fails only on that). With `DOTFILES_APT_CACHE`,
  `config.ubuntu-cache.toml` remaps the snapshot hosts through
  `http://HTTPS///snapshot.ubuntu.com/...` (never the ID itself), and the image
  normalizes back to https at the end of the build.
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
  the pin or falls back to another mirror. It is skipped with `DOTFILES_APT_CACHE`,
  because the cache may still serve the files. The retries also cover each `.deb`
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
  after 7 days, and `deps:apt-pin --check --max-snapshot-age <days>` (used by the
  `apt-bump` check job with `APT_SNAPSHOT_MAX_AGE_DAYS`, default 14) fails.
- **`apt-bump` credentials**: the bump jobs run in the `apt-bump` environment
  (deployment branches: `main` only) and read the variable `APT_BUMP_CLIENT_ID`
  and the secret `APT_BUMP_PRIVATE_KEY`. A missing value fails the job with an
  `::error::` annotation instead of skipping. The pull requests are not
  auto-merged; they ship through the usual review path.
- **Per-arch skew & exact-pin guard**: matching candidates across both arches
  stay `"apt:<pkg>" = "<ver>"`; packages whose candidate differs by arch split
  into `"apt:<pkg>:amd64" = { version = "...", os = "linux/x64" }` and
  `"apt:<pkg>:arm64" = { version = "...", os = "linux/arm64" }` (and collapse
  back once versions align again). Both forms match Renovate's `deb` manager.
  The `container-apt-pins` hk step and `mise doctor project` check fail if any
  `config.container*.toml` uses `"latest"` or any non-exact value.

```sh
mise run deps:apt-pin --check              # exit non-zero on drift or non-exact pins
mise run deps:apt-pin                      # update pins in place across amd64 & arm64
mise run deps:apt-pin --group ubuntu      # one group; moves APT::Snapshot with the Ubuntu pins
mise run deps:apt-pin --check --fail-on gone --max-snapshot-age 14  # what the daily workflow runs
mise run deps:apt-pin --resolver container --no-cache  # older container path, bypass pc:3142 cache
```
