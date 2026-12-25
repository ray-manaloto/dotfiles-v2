# Handoff: mac-cpu-hogs (lead 2026-12-06 18:3x; replaces tart-vm-cpu; NO gate slot while diagnosing; spec `~/dev/tmp/lead-2026-11-30/retro-2026-12-06-mac-cpu-hogs.md`)

unblocks: none
Why (seen by the lead at about 18:25): host top shows mds_stores 122% (up 3h11m) and mds 59% (3h14m); the Tart VM is not in the top six; inside the VM it is idle (`top` itself 2.4%); ~/.tart (124 GB) is not .noindex and Spotlight is enabled on Data. The shepherd's earlier 257% Tart VM reading was a single sample that probably coincided with the lead's ready:table probing (inferred); one frame is not a steady state.
Diagnose, read-only, no sudo: (1) what Spotlight is indexing (mdutil -s, mdfind or sample the process; which trees are bulky and not .noindex); (2) VM CPU in a quiet window versus during a vm sync (multi-sample, record the sample count and interval). Only the lead or an ordinary `pr:land` lock-step sync may start a `vm sync` (this agent must never run `vm` tasks); if no `vm sync` occurs during the diagnosis window, record the in-sync VM comparison as `not obtained (no vm sync ran during diagnosis window)` and complete the diagnosis from the quiet-window multi-sample baseline. Command plus output lines as evidence, else mark inferred.
Then ONE small PR: host-hygiene row `host-sustained-cpu` — multi-sample (N samples, stated interval, stated threshold), an allowlist with a reason per entry, and a Spotlight bulky-tree sub-check. Red-first candidate: ~/.tart (a bulky tree outside .noindex). Unit test with stubbed samples for the logic; the file-fact part is a doctor check per the verification-altitude skill.
Proposals for the OWNER, not actions: moving ~/.tart (to a .noindex directory) and changing Spotlight settings. Write them as proposals with pros and cons in the PR body; do not do them.
Rules: do not stop, restart or alter the VM or run vm tasks (never trigger `vm sync` yourself; observe only if the lead or `pr:land` runs one); merge main, never rebase; gates via `gate:slot` and `pr:ship-gates` per task-agent-brief step 4 only for the PR; pr:ship to READY; the lead merges.

## Scope add 2026-12-06 (lead, `~/dev/tmp/lead-2026-11-30/retro-2026-12-06-spotlight.md`)

- Owner request (verbatim): "research mise features for bootstrap settings for spotlight". Research all 8 routes + the browser fallback: mise bootstrap parts (macos-defaults / [bootstrap.settings.macos], [bootstrap] files, [env]) and whether any can declare Spotlight exclusions; the TART_HOME relocation to ~/.tart.noindex (verify Tart honors it); .metadata_never_index on macOS 27; jdx/mise issues and discussions; community dotfiles.
- The Spotlight sub-check uses a declared bulky-tree list (red first ~/.tart, 124 GB, not .noindex).
- The report ends with a "Findings disposition" table, and re-samples mds/mds_stores CPU after any change to confirm it.
- Owner-visible host changes stay proposals, asked via the lead with options naming what each affects.
