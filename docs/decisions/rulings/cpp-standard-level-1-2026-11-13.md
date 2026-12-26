# cpp-standard Level 1 rulings (owner, 2026-11-13)

Source of record: the egm brainstorm level 1 run by egm-level-1 (t2hh). The rows here are summaries; the full
cs:D1-cs:D24 table with evidence is in `~/dev/github/ray-manaloto/cpp-standard/docs/designs/level-1/decisions-log.md`.
The brief is `concepts_brief.md` in the same folder, the Goldfish review is `goldfish_brainstorm_report.md`, and
`research/` has 20 reports. All of these are uncommitted and wait for the owner's review flow.
Next step chosen by the owner: `/egm:egm-draft`. Nothing was dispatched.

## Rulings

- **cs:D1/cs:D3, compiler roles.**
  - LLVM is the daily compiler and runs the sanitizers.
  - GCC 16.2 is the Linux gate, with Valgrind and reflection.
  - clang-p2996 is the reflection reference.
  - Each compiler uses its matching coverage tool, and 100% coverage is required per compiler.
  - Reflection projects have no plain-LLVM preset: upstream clang 23 has no P2996. Non-reflection projects use all
    3 compilers.
- **cs:D2, where GCC comes from. PROVISIONAL.**
  - Mac: Homebrew gcc 16.2.0. The conda osx GCC is built with libc++ and miscompiles (hft ADR 0005).
  - Linux: ~~conda gxx 16.2.0~~ apt g++-16 16.2.0-3ubuntu1 from Ubuntu 26.10 (amended by cs:D25).
  - Goldfish suggests GCC may be Linux-only.
- **cs:D4, other projects.**
  - Park all other C++ projects: hft, cpp-utilities, the templates, cpp-playground and hftuniversity.
  - Copy pieces into cpp-standard when they are needed.
  - The glaze worktrees fold into the glaze FIX repo in Level 2.
- **cs:D5, what cpp-standard is.** The written standard, a reference project and reusable GitHub Actions workflows.
  glaze FIX, in its own repo, builds on it after Level 1.
- **cs:D6-cs:D9, build setup.**
  - cs:D6: each compiler uses its own standard library: libstdc++, libc++, and p2996's libc++. One vcpkg triplet per
    combination.
  - cs:D7: vcpkg from day one.
  - cs:D8: hand-written, layered CMake presets, with CMake 4.5.
  - cs:D9: sccache. GCC presets have no compiler launcher.
- **cs:D10/cs:D12/cs:D13, environment and images.**
  - One mise bootstrap project builds the Mac environment and Ubuntu 26.10 images (cs:D25; was 26.04) for arm64 and amd64.
  - Linux LLVM comes from apt.llvm.org with exact pins. PROVISIONAL.
  - No `mise oci build`: it ignores apt sources, and that was reproduced.
- **cs:D14/cs:D23, progress and collisions.**
  - cs:D14: a daily digest that uses no model, plus EGM run on events: drift-report when design-linked code changes,
    review when a doc changes.
  - cs:D23: one worktree per agent, a merge queue, and a local cap check. This replaces cs:D15.
- **cs:D16, CI. Fence details are PROVISIONAL.**
  - cpp-standard goes public in the free `ray-manaloto` org.
  - Heavy jobs run on self-hosted runners: the PC, and the Mac through a Tart VM. They are fenced by actor.
- **cs:D17/cs:D18, isolation. cs:D17 is PROVISIONAL until the M0 spike (cs:D24) reports.** If agents fail in the Tart VM
  in M0, the agents stay on the host and cs:D17 shrinks to "builds run in the VM and containers" (owner, 2026-11-13).
  - C++ work is fully isolated in a Tart macOS VM, agents included, and in Linux images.
  - The host's global scope and dotfiles are not dependencies.
  - dotfiles' C++ parts retire.
- **cs:D19-cs:D22, tools, canary and the owner's encoder.**
  - cs:D19: two tool tiers, gate and report.
  - cs:D20: a reflection canary built from glaze, reflect-cpp, simdjson and rosetta.
  - cs:D22: the owner writes a FIX-shaped reflection encoder of about 100 lines.
- **cs:D21, schedule.** Level 1 ends 2026-11-27. glaze FIX starts then whatever the state.
- **cs:D24, M0 spike approved.**
  - Tart with an image of about 30 GB.
  - gcov on GCC modules.
  - p2996 with compiler-rt.
  - Recorded only. The owner assigns the work.
- **cs:D25, image base and Linux toolchain (owner, 2026-11-13).**
  - Ubuntu 26.10 "stonking", pinned by digest, replaces 26.04 everywhere. Move to 27.04 when it ships (26.10 is
    supported until about July 2027).
  - Linux GCC 16.2.0 comes from the 26.10 archive: apt `g++-16` = `16.2.0-3ubuntu1`, pinned. No conda in the images.
  - LLVM 23 comes from apt.llvm.org `resolute-23`: there is no stonking suite, and it was tested working on 26.10
    arm64.

## Superseded for cpp-standard only (owner, 2026-11-13); still in force elsewhere

cs:D21 also changes the "Level 1 is done when" line in [cpp-direction-2026-11-13](cpp-direction-2026-11-13.md).
It turns that line from a gate into a timebox: the tier-1 items green on 2026-11-27 become the standard, the rest
become dated tickets, and glaze FIX starts regardless. decisions-log cs:D21 cites "Owner, 2026-11-13".

- [compiler-install-sources](compiler-install-sources.md): superseded by cs:D1, cs:D2 and cs:D12.
- [one-lane-at-a-time](one-lane-at-a-time.md) and [one-lead-per-project](one-lead-per-project.md): replaced by
  cs:D23 (a worktree per agent, a merge queue and a cap check).
- [dotfiles-lead-sole-installer](dotfiles-lead-sole-installer.md): partly superseded for C++ work by cs:D13 and cs:D17,
  because the cpp-standard bootstrap installs into the VM and the images.

> **Scope (owner, 2026-11-13):** binds cpp-standard only. See [cpp-standard-isolated-2026-11-13](cpp-standard-isolated-2026-11-13.md).
