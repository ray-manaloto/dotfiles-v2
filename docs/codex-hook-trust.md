# Codex hook trust, live probe and stale sessions

Codex hooks fail in three distinct ways. Each has its own check, and the
doctor, `hk` and the git hooks all run the same code as the mise tasks.

| Failure | Check | Task |
| --- | --- | --- |
| Trust hash drift (modified, untrusted, unmigrated hooks) | doctor `codex-hook-trust` | `mise run codex:hook-trust --check` |
| A hook no longer runs (missing binary, exit 1, non-JSON, timeout) | explicit live probe | `mise run codex:hook-probe --live` |
| A running session still holds the old trust | WARN in `codex-hook-trust` | `mise run codex:hook-trust --stale-sessions` |

## Trust model

Codex hashes the plugin bundle on every hook run and compares it with the trust
it loaded when the process started. After a pin bump or `--repair`, sessions that
started earlier fail their hooks until restarted.

- `codex:hook-trust --check` is read-only. Its exit code is the verdict, and the
  doctor reports exactly that verdict (no code filtering, so the two cannot
  disagree). A non-zero exit with no listed error becomes its own error.
- A legacy `.hook-trust` baseline that differs from the bundle blocks only while
  a sibling hook of the same plugin still lacks `trusted_content_hash`. Once every
  sibling is migrated it is benign.
- Orphaned plugin `[hooks.state]` entries are advisory findings (WARN, no error); `--repair` prunes them.
- A user hook is repo-declared only when it comes from the user `hooks.json` and its event, matcher, command, timeout and
  async flag all equal a hook declared in `assets/codex/dcg-hooks.json` or `learn-hooks.json` (dcg, heredoc hint,
  planning guard, learn, compact re-inject). `--repair` trusts exactly those, once, on every environment, after the hooks file is rendered.
  A declared hook that is missing from `hooks.json` or changed there fails the check; `mise dot apply` re-renders
  `hooks.json`, then run `--repair`. Any other user hook, and every project hooks file, stays unapproved for review in
  Codex `/hooks` and is only a warning.
- Stale user-hook `[hooks.state]` rows (no hook at that position any more) are reported as a WARN and never deleted:
  they are harmless and can be removed from `config.toml` by hand.
- `--repair` also re-trusts plugin hooks and prunes benign legacy baselines, then prints the restart list.
- Every sync path runs `--repair --managed-plugins-only` right after `host:trust`, on every target (container:up/sync, pc:sync,
  vm:up/sync, pr:land): only declared Codex plugins whose installed cache tree matches their pinned commit in
  `reviewer-plugins.json` are approved automatically (D37, D103), with repaired keys printed rather than hidden;
  other modified, unpinned, or untrusted hooks stay unapproved for explicit review. The Mac lock-step sync repeats the
  repair after it renders `hooks.json` and then fails the target on `--check`. The other repair steps are warn-only; the
  `codex-hook-trust` and `guest-harness-trust` checks are the gates, and `codex-hook-trust` fails when a declared hook
  has no trusted row or is modified.

## Probe and restart-list guarantees

- Plugin hook drift: `--repair` accepts the installed bundle hash as-is, so confirm the
  bundle is the pinned, reviewed version first (`codex:plugin-update <plugin>` prints the
  hook-surface diff). `--repair` and `--stale-sessions` are mutually exclusive.
- Probe launch mirrors the harness: Codex hooks run under `$SHELL -lc` (fallback `/bin/sh`),
  Claude hooks under `/bin/sh -c`, in a per-hook scratch directory with
  `CLAUDE_PROJECT_DIR`, `CODEX_HOME` and `CLAUDE_CONFIG_DIR` set explicitly.
- Hook environments drop Codex's non-inheritable variables and any name containing
  KEY, SECRET, TOKEN, PASSWORD or CREDENTIAL (and `FNOX_*`, `DOPPLER_*`).
- Probe errors and JSON never echo hook stdout, stderr or command text.
- Incomplete `hooks/list` discovery, malformed Claude settings, an unknown `--harness` and
  an explicit invalid `CODEX_HOME` all fail closed. Claude `disableAllHooks` and
  `allowManagedHooksOnly`, non-command Codex handlers, and matchers that select no sample
  tool are reported as unprobed.
- The restart cutoff is stored per Codex home, only moves forward, is recorded before optional
  post-processing, and is not advanced by an identical `plugin-update` reapply. A failed `ps`
  or an unreadable marker is an error, not an empty list. Stale sessions list only the
  current user's Codex processes (home provenance is not visible to `ps`), with no argv.

## Live probe

`mise run codex:hook-probe --live` runs every Codex hook (from the `hooks/list` RPC, including
plugin hooks) and every hook in `~/.claude/settings.json`. For each hook it sends
a sample event payload from an empty scratch cwd and checks:

- the first command token resolves (static check plus runtime rc 127);
- exit code 0 and completion within the declared timeout (capped at 100s);
- the stdout JSON contract for the event. Plain text is accepted only for
  `SessionStart`, `UserPromptSubmit` and `SubagentStart`, and only when it does
  not start with `{` or `[`.

Hooks Codex would refuse to run (`modified` or `untrusted` trust status) are skipped,
not executed. Configured hooks otherwise run for real with the live environment and
`CODEX_HOOK_PROBE=1`, each in its own scratch cwd, so hooks with side effects (ledgers,
telemetry) may write state; hooks should honor `CODEX_HOOK_PROBE`.

Failures are fail-closed and name the harness, event, hook label and the fix.
A harness whose home or binary is absent is skipped. Probes run with
`MISE_AUTO_INSTALL=0` and `MISE_NOT_FOUND_AUTO_INSTALL=0`.

## Stale sessions

`--repair` and `plugin-update --apply` write a per-Codex-home marker
`$XDG_STATE_HOME/codex-trust/trust-changed-at-<digest>.json` (default
`~/.local/state`; `<digest>` is the first 12 hex characters of the SHA-256 of the
resolved Codex home path). `codex:hook-trust --stale-sessions` (read-only) compares it
with `ps` start times of running Codex TUI, `exec` and `app-server` processes and
prints `restart these Codex sessions: <pids>`. The doctor shows the same list as
a WARN. On the Mac host, a successful repair that changed trust, an applied plugin
update, and a reviewer-plugin sync that changed a Codex plugin or marketplace run `mise run codex:restart-stale`. The
plugin sync passes `--plugin-changed`, which first runs `codex:hook-trust --repair --managed-plugins-only`: a bumped pin
changes the plugin's hook hashes. It restarts no tab while `--check` reports a blocking finding
(it exits 1 and names the review commands); a failed repair also makes the task exit 1. CI and guest runs use dry-run
behavior. To preview the decisions on the host, run
`mise run codex:restart-stale --dry-run --json`.

The task matches stale TUI PIDs to local Herdr foreground processes. It takes the
resume ID from the process's open rollout in the affected Codex home for that
cwd. When the launch arguments include a resume ID, the open rollout must match.
The replacement inherits the selected Codex home.
It waits for a working turn using `hc wait` and submits `/quit` with
`hc send --if idle`. A refused send, including a turn starting during the wait,
leaves the tab pending. A tab must reach `finished` before it can be closed.
Shared tabs, the calling terminal and the last tab in a space stay open.

The replacement opens in the same space and folder with the original tab name.
Codex restores the thread's saved model and effort. Other configuration and
working-directory flags carry over. The task reads the replacement
terminal to verify the continuation prompt and check for a plugin-hook failure.
`--json` includes each tab's status, reason and replacement address when available.
`--wait 45s` sets the turn/exit wait budget and the replacement verification budget
(default 30 seconds each). Run the task again to retry pending sessions.

Herdr saves the foreground session's Codex home in the terminal snapshot and
uses that home for profile checks and recovery. Resume manually if the snapshot
lacks an absolute home, including snapshots from older versions. This also
applies to sessions without a profile. Herdr drops a profile that only selects
a model or effort and keeps one that only sets other options, such as a read-only
sandbox. Resume manually if the profile mixes both, is missing or is invalid.

## Wiring

Doctor, the hk pre-commit step `codex-hooks-live`, and post-merge check hook trust.
Run `mise run codex:hook-probe --live` explicitly to replay configured hooks.

Which declaration live hooks are judged against depends on where the check runs:

- **Main checkout** (doctor, post-merge, the post-land sync): strict. Live `hooks.json` must equal the checkout's own
  `assets/codex/{dcg,learn}-hooks.json`, so a merged hook that is not yet deployed fails until `mise dot apply` and
  `--repair` run.
- **Linked worktree** (pre-commit and `pr:ship-gates` on the shipping machine): live hooks are judged against the
  deployed declaration, `~/.config/mise/assets/codex/{dcg,learn}-hooks.json`. Those are the files `[dotfiles]`
  merges into `~/.codex/hooks.json`. On the Mac host they link into the main checkout. On guests they are the
  bootstrapped copy, so a guest with no deployed global config fails with "run `mise dot apply`". The home comes from
  the account database, not from `MISE_CONFIG_DIR`, `XDG_CONFIG_HOME` or `HOME`, so a branch `[env]` cannot swap in
  a smaller declaration. Inherited `GIT_DIR`-style variables are ignored when telling a worktree from the main
  checkout. Tampering or drift against the deployed declaration still fails. Hooks the branch adds, changes or removes are
  printed as `declared, deploys after merge: ...` and `removed on this branch, stays live until merge: ...` lines;
  they are info, not failures.
- The doctor passes the deployed declaration with `codex:hook-trust --check --declared-dir <dir>`. The flag is
  check-only and refused with `--repair` and `--stale-sessions`, so `--repair` always trusts the declaration bundled
  with the library. A missing or unreadable declaration, or one that declares no hooks, is an error, never an
  empty set. If git cannot tell a worktree from the main checkout, the check runs in the strict mode.

Repair and plugin-update JSON include `restart_tabs` when the restart task reports its results. An empty array means it found no candidates. A restart failure preserves the original mutation details, adds `ERR_RESTART_FAILED`, and sets `rc` to the command exit status.

## hk version lockstep

`hk-config` v3.2.0 uses `hk:/` module URIs and requires hk 2.19, and the doctor
keeps the hk import, `[tools].hk` and `GATE_INERT_BASELINE_HK` on one version.
Bump hk, the `hk-config` SHA and the regenerated
`GATE_INERT_BASELINE` together. knowledge-base-v2 and cpp-core compare their own
hk pin with ours (doctor check `hk-pin-match`) and follow right after: hk 2.19 runs
their old pin, but an older hk refuses a newer `min_hk_version`. In this repository, too,
`hk.pkl`, the baseline and hk itself belong together: after the sync an open branch must merge `main`
before its next push, or `ship-protocol` refuses the changed hk defaults.

## Owner apply steps (live host)

1. `mise run codex:hook-trust --repair`
2. `mise run codex:hook-trust --stale-sessions`, then restart the listed sessions.
3. `mise doctor project` and confirm `codex-hook-trust` passes.

## Upgrade and probe notes

- The restart cutoff moved to a per-home file, and the old global marker is not read. After upgrading, restart all Codex sessions that predate your last trust change.
- The probe points `CLAUDE_PROJECT_DIR` at a scratch directory, so user hooks that call `$CLAUDE_PROJECT_DIR/...` scripts report a missing binary in the probe even when they pass inside a real Claude session.
- `hook-trust` refuses to detect or prune orphans when `hooks/list` returns no scope entry or reports discovery errors.
- Codex's `codex-plugin-bundle-v1` content hash covers `.git/` in the installed plugin directory. Upstream
  skips only `__pycache__`, `.venv`, `*.pyc` and `*.egg-info`
  ([plugin_fingerprint.rs](https://github.com/openai/codex/blob/2bf2bdf82c33f4c66ba3f0767b8e4b6a933aac40/codex-rs/hooks/src/engine/plugin_fingerprint.rs#L37-L47),
  unchanged at `rust-v0.180.0`, reported as [openai/codex#56793](https://github.com/openai/codex/issues/56793)), and
  `plugin_content_hash` mirrors it. So a new clone of the same commit, or a plain `git status` that rewrites
  `.git/index`, flips the plugin's hooks to `modified` although no plugin file changed. Two steps prevent that (#1916):
  - After `codex plugin marketplace add`, the reviewer-plugin sync runs `codex plugin marketplace upgrade <name>` for a
    pinned marketplace. Only that command writes the install receipt. Without a receipt, the next Codex start clones the
    marketplace and installs its plugins again, right after the approval. Codex allows the upgrade 30 seconds; when it
    fails, the sync prints a `DEGRADED` line and the next sync repeats it.
  - `--repair --managed-plugins-only` removes the root `.git/` of a pinned plugin's installed copy once the content is
    verified against the pin, then lists and verifies again and trusts the hash Codex reports without it. Codex needs
    `.git/` neither to list nor to upgrade the plugin and brings it back only with a new install, which a sync repairs.
    The removal changes the hash once. So a copy whose approval is still valid keeps its `.git/` while a Codex process
    of the user runs on this host or in this guest, and gets it back when no new approval was written. All copies are
    verified before the first removal, and managed repairs wait for each other, at most 5 minutes. The output says `[.git removed]` or
    `[.git kept]` with the reason.
