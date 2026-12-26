---
type: Ruling
title: "How compilers are installed on macOS and Linux"
description: "The single written statement of where each machine gets LLVM/clang, at what version, who owns it and where it is pinned. Every lane page that builds C++ links here."
tags: [ruling, compilers, llvm]
status: active
---

> **Replaced in dotfiles-v2:** the Linux images row. LLVM 23 is now the locked official release tarball (`docs/deps/apt-pins.md`, #1004), and D87 pins the remaining apt inputs.

The owner asked for this on 2026-11-10 via glaze-fix-lead (t2d1), "so the flip-flopping stops". Chief-of-staff (t2c2) drafted it from that day's owner rulings. It turns `active` once hft-lead, dotfiles-lead, windows-desktop-lead and glaze-fix-lead have each confirmed it. **Change it only through a new owner ruling, never in a lane.**

## The rule

| Machine | LLVM / clang source | Version | Owner | Pinned in |
|---|---|---|---|---|
| macOS (every Mac) | Homebrew `llvm` (+ `lld`), installed by dotfiles mise bootstrap (`brew:llvm`, `brew:lld`) | 23.1.5 | dotfiles-lead | dotfiles `unix/home/.config/mise/config.toml`: `[vars] llvm = "23.1.5"` and `llvm_major = "23"`; `[bootstrap.packages] "brew:llvm"` and `"brew:lld"` = `{ version = "{{ vars.llvm }}", os = "macos" }`; `[env] CC`/`CXX` point at the keg via the `system_brew_prefix` template (no literal path). Checked by `mise run toolchain:verify` and `//home:integration` |
| Linux images: Docker, devcontainers, CI runners | apt.llvm.org, installed through mise (`[bootstrap.apt.sources]` + `apt:` pins; owner rule 2026-11-09: images install tools with mise, not apt or curl) | whatever apt.llvm.org provides for the stable branch (today the rolling snapshot `1:23.1.6~…`, 11-08). Owner, 2026-11-10: "just use whatever apt.llvm.org provides"; daily GitHub Actions jobs rebuild the Linux Docker images and devcontainers to keep them current. No exact pin; each image records the version it got | hft-lead for hft images; dotfiles-lead for `mise bootstrap apt` (ticket 51) | dotfiles `[vars]` llvm (the same var as the Mac row) and its bootstrap apt entries (dotfiles-lead). hft: `tools/toolchain/mise.toml` with root `mise.lock`, checked by `tools/toolchain/check.py` (hft-lead). **Today, until ticket 51,** the hft Toolchain image still uses conda `clangxx` 23.1.4, plus BOLT and lld from the LLVM 23.1.4 release tarball pinned by sha256 in `tools/toolchain/build.sh` (`llvm_version`). |
| hft repo on the Mac | the Mac row: the global CC/CXX from dotfiles (ticket 50 removes hft's conda override in `mise.macos.toml`) | 23.1.5, refused on mismatch by the profile check for catalogue profile `clang23_1_5` | hft-lead | catalogue pin `tools/presets/PklProject.deps.json` (profile-catalogue 0.2.0 after ticket 50) |
| PC host pc (omarchy) | **none on the host.** C++ runs only in containers or VMs, which follow the Linux row | n/a | dotfiles-lead owns the host toolchain; windows-desktop-lead runs the PC | nothing to pin: the dotfiles global mise config is not active on the PC host and CC/CXX are unset there (windows-desktop-lead, 2026-11-10). Owner OK'd 2026-11-10 removing the pacman `clang` set only (clang, llvm, llvm-lit, compiler-rt, clang-libs; `llvm-libs` stays for mesa and perf), checked with the print-only dry run `pacman -Rsp clang`. Removal is tracked in windows-desktop `STATUS.md` ("Slim host" open item) and runs once dotfiles-lead signs off. **windows-desktop-lead corrections:** the runner image `local/gha-runner` (windows-desktop branch runner-containers, `omarchy/runner/Dockerfile`, Ubuntu 24.04) installs no LLVM; its jobs and the CLion devcontainer get compilers only from the Linux-row toolchain image. Host gcc 16 (pulled in by `base-devel`), cmake and ninja are still on the host: not covered by the clang-only OK, so a later owner decision under the slim-host ruling |

Outside this rule by design: `clang-p2996` (Bloomberg's P2996 fork) is built from source by dotfiles `python/toolchains/p2996` and installed with a `-p2996` suffix; it is a separate compiler, not an LLVM release.

## Other compilers (outside the LLVM rows; listed so nothing is implicit)

| Compiler | Source | Version | Owner | Pinned in |
|---|---|---|---|---|
| gcc on macOS | Homebrew `gcc` through dotfiles, by absolute path (owner, 2026-11-07: conda gcc miscompiled on the Mac) | 16.2.0 | dotfiles-lead | dotfiles global mise config |
| gcc in Linux images | conda `gxx` today (hft root `mise.toml`/`mise.lock`, os = linux) | 16.2.0 | hft-lead | hft `mise.lock`; see open point 6 |
| clang-p2996 | built by dotfiles (`python/toolchains/p2996`) from Bloomberg's fork; not an LLVM release, so outside the LLVM rule | commit 562409c7 (catalogue 0.2.0) | dotfiles-lead | dotfiles toolchain pin; hft ticket 52 |
| BOLT (llvm-bolt, merge-fdata) in hft images | LLVM release tarball, sha256-pinned (dropped apt.llvm.org on 2026-11-05: one moving build per arch, not pinnable) | 23.1.4 → 23.1.5 in ticket 51 | hft-lead | `tools/toolchain/build.sh` |

## Not used (each was tried and dropped)

- conda-forge `clangxx`: its latest is 23.1.4, with no 23.1.5, and it blocked hft ticket 50. It leaves the Mac in hft ticket 50 and the hft Linux image in ticket 51.
- Ubuntu-stock clang (Ubuntu's own `clang-19` package): only two glaze-fork session notes mention it, as records of past Linux runs; glaze-fix-lead annotates them (commit on `fix/next`, not rewriting history). glaze-fix-lead's review found 5 places that differed; the other 3 (lane page x86 plan, design page, an old research quote) said conda `clangxx` or named no source, and are corrected.
- pacman `clang`/`llvm` on the PC host: removed under the slim-host ruling.

## Related decisions

- The host keeps only the minimal mise-first tools that containers and VMs need, with updates and firmware current (owner, 2026-11-10).
- vcpkg triplets are one shared set: dotfiles pins the cpp-utilities profile catalogue and renders a shared overlay of declared profiles. hft keeps its in-repo triplets. Paths stay out of the ABI hash (owner, 2026-11-10; see open-issues #22).
- Tool and global changes go through dotfiles-lead: [tool-and-global-changes-via-dotfiles-lead](tool-and-global-changes-via-dotfiles-lead.md).
- Evidence: hft `docs/research/llvm-source-mise-first.md`.

## Open points for the leads to settle here

1. Exact pin locations, with file and key, for each row (dotfiles-lead, hft-lead).
   - dotfiles-lead (2026-11-10): Mac and dotfiles Linux rows filled above. hft-lead to fill the hft image row.
2. How a version bump happens: who proposes it, and whether all rows move together.
   - dotfiles-lead proposal: `[vars] llvm` in the dotfiles global config is the one version source for every row dotfiles owns, so the Mac brew pin moves in one reviewed PR; on Linux only `[vars] llvm_major` (the package names, e.g. `clang-23`) comes from it, with no exact apt version (owner point 5, 2026-11-10) (install first, then edit `[vars]`; `//home:integration` fails until the installs match). Image owners bump their Dockerfile pins to the same version in the same window. Whoever needs the bump asks dotfiles-lead; a bump that leaves rows on different versions needs an owner ruling.
3. Build preset names contain the clang version, so every compiler bump renames them (side note 2026-11-10). Decide whether to keep that. **hft-lead:** this is the owner's open D-18 question (major-only compiler names); it overlaps option 2 of the triplet research. The leads do not settle it here.
   - glaze-fix-lead input for D-18 (glaze-build-setup presets `gcc16-*`, `clang23-*`, `p2996-*`): glaze already uses the major version only, so a patch bump (23.1.5 to 23.1.6) renames nothing; a major bump changes the ABI, the triplets and the compiler check (`cmake/glaze-fix-check.cmake` accepts only 23.x and 16.x), so a rename then is deliberate.
4. Windows: MSVC or clang-cl for the CLion pilot, if any (windows-desktop-lead).
   - windows-desktop-lead (2026-11-10): **neither; no Windows toolchain.** pc no longer runs Windows (wiped and reinstalled as Omarchy Linux on 2026-11-09). The CLion pilot is CLion on the Mac with a Remote Dev Container over SSH to the PC's Docker, so it uses the Linux row. No Windows VM is planned; if one is ever wanted, MSVC vs clang-cl needs its own owner ruling.

5. **Can apt.llvm.org pin an exact 23.1.5?** (hft-lead) On 2026-11-05 hft found that apt.llvm.org keeps one moving build per suite and arch (a branch snapshot labelled 23.1.6 at the time), so an exact release could not be pinned and BOLT moved to the release tarball. That must be re-checked before ticket 51; hft's research note is checking it now. dotfiles-lead also plans an exact `apt:` version pin. If an exact pin is impossible, the Linux row needs a new owner ruling, for example apt.llvm.org with a version check, or the LLVM release tarball through a mise backend with a sha256. Separately, `mise oci build` was found to ignore apt sources on 2026-11-05; check it again at mise 2026.11.6.
   - **Re-checked 2026-11-10 (hft research `docs/research/llvm-source-mise-first.md`, ws-50-mac-repin b243fd9).** apt.llvm.org cannot give an exact 23.1.5. On noble branch 23, every package on both amd64 and arm64 is the same nightly, `1:23.1.6~++20261108033755+c47d7823685a-1~exp1~…`. No 23.1.5 build exists and older builds are not kept. Ubuntu has no noble llvm-toolchain-23. `mise oci build` still ignores apt sources at v2026.11.6. The dotfiles plan also needs `suites = "llvm-toolchain-noble-23"`, because the default is the 24 snapshot. The list must add clang-tidy-23, clang-format-23, llvm-23 and bolt-23. IWYU and the MSan libc++ have no apt source. **Owner ruling, 2026-11-10:** "just use the latest stable official releases from apt.llvm.org, dont overcomplicate this". Clarified the same day: "what i mean was that just use whatever apt.llvm.org provides, we will just run daily gha ci/cd jobs to keep updating our docker images/devcontainers for these linux images". The Linux row takes whatever apt.llvm.org serves: no exact pin, no tarball route, and no patch-level check. Each image records the version it got. A daily GitHub Actions job rebuilds the images (ticket 51 scope; runner choice and minutes still need the owner's estimate approval). The hft catalogue profile name for Linux (it may read 23.1.6~ while the Mac reads 23.1.5) is handled in hft ticket 51, together with the owner's D-18 question.
6. **gcc in Linux images** is still conda `gxx` 16.2.0. Today's rulings cover LLVM only. Keep it, or move it to an apt or mise source? (owner, raised by hft-lead)
   - **Owner ruling, 2026-11-10: keep conda `gxx` 16.2.0 in Linux images (hft and glaze).** "the apt ruling is for llvm/clang". hft-lead checked: Ubuntu 24.04 has no gcc-16, and the ubuntu-toolchain-r/test PPA's g++-16 for noble is `16-20260315-1ubuntu1~24~ppa1`, a pre-release snapshot from March, not 16.2.0. Research done (hft `docs/research/linux-gcc16-source.md`, e3ca946): the PPA is not current. It is labelled "Toolchain test builds", unsupported, with one uploader and nothing uploaded since 2026-03-20. It never shipped 16.1 or 16.2, nor 15.3, 14.4 or 13.5. Ubuntu 26.04's g++-16 is also a snapshot. conda-forge gxx 16.2.0 exists for linux-64 and linux-aarch64, which confirms the ruling.
   - glaze-fix-lead: glaze needs GCC 16.2 in its Linux images too (gcc16 presets, with `-freflection`), so whatever source the owner picks should serve both; Ubuntu 24.04 has no GCC 16 package.
   - **Mac pin strength (owner, 2026-11-10):** the version check is enough. Homebrew keeps only its current llvm, so when it moves, dotfiles-lead bumps `[vars] llvm` and hft runs a catalogue bump ticket. No local copy is kept.
   - **Mac libc++, owner ruling 2026-11-11: link the Homebrew keg's bundled libc++**, as Homebrew's llvm caveat and formula test do. With `P=$(brew --prefix llvm)`, the flags are `-D_LIBCPP_DISABLE_AVAILABILITY`, `-L$P/lib/c++ -L$P/lib/unwind -lunwind -Wl,-rpath,$P/lib/c++`, and `CMAKE_CXX_STDLIB_MODULES_JSON=$P/lib/c++/libc++.modules.json` for import std (llvm#109895). Binaries then depend on the keg, which is fine for local build and test. Evidence: hft `docs/research/mac-homebrew-libcxx.md` (57a826a). Applied in hft ticket 50.
7. **Bump procedure (hft-lead's view on point 2):** the Mac and Linux LLVM pins come from one dotfiles `[vars]` llvm, so they move in one dotfiles PR. The hft catalogue profile (`clang23_1_x`) and its pin then move in an hft ticket, as tickets 49 to 52 did.
8. **clang-p2996 in Linux images** (glaze-fix-lead): the clang-p2996 row covers the Mac, built by dotfiles. glaze's p2996 presets also need it in Linux images and devcontainers (with its own libc++, `clang-p2996`/`clang++-p2996` names). Who builds it for Linux x86_64, at the same commit (562409c7 today), and where is that pinned? A from-source build is long, so it likely needs a cached image layer or artifact.

## Confirmations

- [x] hft-lead (t2cq), 2026-11-10: hft rows and pin locations filled; open points 3 and 5 to 7 added. The Linux row's exact pin stays open on point 5.
- [x] dotfiles-lead (t2c5), 2026-11-10: rows and pin locations filled; open points 1 and 2 answered
- [x] windows-desktop-lead (t2cv), 2026-11-10: PC host row corrected (runner image has no LLVM; host gcc/cmake/ninja not covered by the clang-only OK) and pin location filled; open point 4 answered (no Windows toolchain).
- [x] glaze-fix-lead (t2d1), 2026-11-10: glaze rows confirmed; D-18 input under point 3, GCC note under point 6, point 8 added (clang-p2996 in Linux images); Linux LLVM pin still waits on point 5

## Exception: no -lunwind in ASan builds on the Mac (owner, 2026-11-11, via glaze-fix-lead (t2d1))

With clang23 and AddressSanitizer, linking Homebrew libunwind (`-lunwind`, `-L <llvm>/lib/unwind`) breaks exceptions. glaze threading_test aborts in ASan's own check (asan_thread.cpp:370) when an exception unwinds through Homebrew libunwind (unw_init_local memcpy).

- With `-lunwind`, it aborts.
- Without `-lunwind`, keeping Homebrew libc++ with the macOS unwinder, it passes 78 of 78. System libc++ also passes.
- Release and TSan builds are fine with `-lunwind`.

**Ruling:** ASan builds on the Mac leave out `-lunwind` and `-L lib/unwind`. Every other build keeps the Homebrew keg flags. hft ticket 50 will likely hit the same problem.

> **2026-11-13, owner:** superseded **for cpp-standard only** by [cpp-standard-level-1-2026-11-13](cpp-standard-level-1-2026-11-13.md). Still in force for every other project ([cpp-standard-isolated-2026-11-13](cpp-standard-isolated-2026-11-13.md)).
