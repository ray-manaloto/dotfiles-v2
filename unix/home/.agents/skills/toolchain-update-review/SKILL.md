---
name: toolchain-update-review
description: >-
  Use when running a cross-OS toolchain, OCI image, Python, hk preset, native
  harness, or OpenWiki dependency update review using `mise run deps:audit`,
  changelog triage, lockfile regeneration, and verification gates.
metadata:
  upstream-kind: original
---

# Toolchain & Dependency Update Review

Standardized, context-free procedure to audit and land tool, OCI, Python, hook, and harness updates across macOS host, Tart VM, and Linux containers.

## Step 1: Run Automated Cross-OS Audit

Always start with the schema-first `deps:audit` task (it scans every global and OS-specific `config*.toml`, including `os = ["linux"]` tools skipped by `mise outdated` on macOS):

```sh
mise run deps:audit --offline --json   # Fast local parity/digest/lock/config scan
mise run deps:audit --json             # Online upstream latest-version & compare-URL scan
```

Check every reported category:

1. **`mise` core binary + OCI:** root `mise.toml` `min_version` and global `config.toml` `min_version` (the floor `host:mise-install` installs), Dockerfile digest-pinned `ghcr.io/jdx/mise`, `tasks/env/doctor`, and `mise-bootstrap-ops` skill.
2. **All global & OS-specific `config*.toml` tools:** macOS, Linux, container, VM, `apt:*`, `brew:*`, `github:*`, `npm:*`, `aqua:*`, `packslip:*`. Verify registry short names (zero backend opt-outs) and `prerelease = true` on hyphenated npm versions.
3. **`uv` / `pyproject.toml` & `uv.lock`:** inspect `[project].dependencies` and `[dependency-groups]` for security/compatibility bumps (`uv lock --upgrade-package ...` when upgrading).
4. **OCI base digests:** `ubuntu:26.10` and `ghcr.io/jdx/mise` in Dockerfile (`docker buildx imagetools inspect` before bumping).
5. **`hk.pkl`:** preset URL (`ray-manaloto/hk-config`) and `Builtins.pkl` `jdx/hk` tag match `[tools].hk`.
6. **Native harnesses:** `claude`, `codex`, `agy`, `opencode`, `hermes`, `zcode` (`npm:zcode-app-cli` validated via `zcode doctor --json` in isolated temp `HOME`).
7. **apt pins and `APT::Snapshot`:** run `mise run deps:apt-pin --check --fail-on gone --max-snapshot-age 14`; bump with `mise run deps:apt-pin` (or let the `apt` upgrade group open the PR). The Ubuntu pins and `assets/container/apt-snapshot.conf` move together (never edit the snapshot ID by hand), and the image build proves the pins install from that snapshot. See `docs/deps/apt-pins.md` (apt pins).
8. **`kb:outdated`:** check OpenWiki checkout pins in `knowledge-base-v2` (respect any documented write holds such as `tailscale`).

## Step 2: Review Changelogs & Smoke-Test Before Applying

- For every proposed bump, inspect upstream release notes (Step 4 automates the delta, breaking-line and repo-file mapping; `gh release view` / `compare_url`) for breaking CLI flags, hook schema changes, seccomp constraints, or checksum mismatches (for example, confirm `pkgs.tailscale.com/stable` publishes an archive before bumping `tailscale`).
- Test pre-release/risky CLI upgrades (such as `npm:zcode-app-cli`) inside an isolated `mktemp -d` `HOME` before updating repo pins.
- Never overwrite live `~/.local/share/mise/installs` manually (`dcg` `custom.mise_protect` + `0555` `host:harden-bins` enforce binary immutability).

## Step 3: Lock, Format & Verify End-to-End

1. Update pins and regenerate lockfiles inside the managed mise config dir with clean environment & `0644` permissions:

   ```sh
   dotfiles_home="$PWD/unix/home"
   MISE_CONFIG_DIR="${dotfiles_home}/.config/mise"
   MISE_OFFLINE=0 MISE_CONFIG_DIR="$MISE_CONFIG_DIR" \
     MISE_GLOBAL_CONFIG_FILE="$MISE_CONFIG_DIR/config.toml" \
     mise -C "$MISE_CONFIG_DIR" lock --global
   chmod 0644 "$MISE_CONFIG_DIR/mise.lock"
   find "$MISE_CONFIG_DIR/locks" -type d -exec chmod 0755 {} + -o -type f -exec chmod 0644 {} +
   ```

   On an `hk` bump, also regenerate the ship-protocol gate baseline in the same PR:
   run `python3 -I -B tasks/py/doctor_checks.py gate-baseline` (one command, all three gated steps:
   `review-receipts`, `betterleaks-commits`, `private-paths-outgoing`), paste its `GATE_INERT_BASELINE = {...}` literal
   over the dict (an inlined argv is fine) and set `GATE_INERT_BASELINE_HK` in `tasks/py/doctor_checks.py`, then
   confirm with `python3 -I -B tasks/py/doctor_checks.py gate-baseline --check` (checks every step, fails if any
   differs; `--step <name>` limits either mode to one step). Keep the `hk.pkl` `hk@` package import on the same version. Otherwise `mise doctor project` fails on `ship-protocol`.

2. Run full verification gates:

   ```sh
   mise run py:codegen --check
   mise run py:test
   mise run host:sync-gemini --check
   hk check --all
   mise doctor project
   ```

3. Complete Stage 1 code review (`--record`), Stage 2 behavioral `--verify`, and bounded `/learn` review before committing or shipping.

## Step 4: Release-Notes Adoption (new features, not just safe bumps)

Run after a mise upgrade pull request lands or the lead asks for a feature sweep. Step 2 asks "is this bump safe"; this step asks "what did upstream ship that we should adopt". The collector is deterministic and zero-LLM; judgment starts at the table.

1. **Collect.** `mise run deps:release-delta --json` (one tool: `--tool mise`; re-read a window: `--tool <id> --from <ver>`). Tools, repos, keywords and `last_reviewed` live in the mise asset `release-review-tools.json`. Per tool it returns every stable release newer than `last_reviewed` (oldest first), the full `notes` body, breaking lines, PR links, and keyword hits with the repo files that use each key. `rc 2` or an `error` item means the upstream was unreadable: fix that first. Check both truncation flags before concluding:
   - Entry-level `notes_truncated` is retained for legacy responses (`false` when the collector supplies the full release body). Treat either a legacy `notes_truncated: true` or a blank `notes` (`""`) as an incomplete/missing source: fetch and verify the full, identified release text before concluding a review, and never manufacture text for a blank published body.
   - Item-level `truncated: true` means the release window is incomplete (the 4-page scan ended before reaching `last_reviewed`, or more than 20 newer releases were capped). Read the missing range with paginated upstream calls (such as `gh release list` or paginated `gh api`), review the gap, and update `last_reviewed` with a reviewed manual edit instead of `--through`.
2. **Map.** For every `breaking` line, open each file in its `repo_files` (a breaking token with `repo_file_count: 0` is cleared evidence, not a finding). For every feature in `notes` that touches a keyword hit, or replaces a custom script, task, or workaround of ours, name the file it would change. Because `notes` holds full release bodies and can be unbounded, apply a finite byte budget to each downstream review packet, split only at release boundaries, and explicitly defer any single oversize release item instead of silently trimming it. Re-grep with `git grep` for any key the collector missed. Confirm syntax in the release PRs and `ctx7` docs (find-docs skill) before claiming it works; `last30days` and `gh issue` searches add field reports for risky items. Cap feature candidates at about 10 per tool; every breaking line still gets a row.
3. **Rank.** Write one table per tool, best first. Columns: rank, change and files, value, effort, risk, needs-bump (`needs_bump` from the collector). Breaking items that hit repo files rank first, as required work.
4. **File as proposals.** Record each accepted item with `mise run learn:propose` (a repeat issue escalates the 5-tier ladder) or a `ROADMAP.md` line. Implementation is a separate task in its own worktree.
5. **Close the window.** Only a verified complete window (`rc: 0`, `truncated: false`, and no missing or legacy-truncated release bodies) can advance `last_reviewed` with `--through`. After the table is filed, per tool, `mise run deps:release-delta --tool <id> --mark-reviewed --through <latest from the Step 4.1 JSON>` advances `last_reviewed` to the version you read (it refuses a truncated tool, a `--through` outside the delta, and any run with errors; without `--through`, a truncated tool is skipped with a warning so you review the gap and edit `last_reviewed` by hand), so a release published mid-sweep stays unread; commit that asset edit with the proposals. Keep tracked-file marker updates manual and never rewrite `release-review-tools.json` in scheduled runs.

Done when every `breaking` line is either cleared (no repo files) or listed in the table with its files, the table exists for each tool with a delta, and `--mark-reviewed` is committed.

Recurrence: run this step by hand after each mise upgrade pull request. A scheduled run belongs in mise (`[bootstrap.*]`) or pitchfork (`cron`) and needs owner approval first.
