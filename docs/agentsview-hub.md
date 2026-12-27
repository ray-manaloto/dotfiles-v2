# AgentsView hub: remote sync and embeddings

What the pc AgentsView hub does that is not obvious from its config. Read this
before changing `hub:mac-pull-key`, `hub:up --mac-ssh`, `hub:vector` or the
`agentsview-mac-pull` row of `hub:status`. The only version pin is
`github:kenn-io/agentsview` in the [global mise config][pin]. Regenerate its
Linux x64, Linux arm64 and macOS arm64 lock entries together. The source links
below identify the implementation reviewed for this update.

> The pc Hub stack tasks (`hub:up`, `hub:down`, `hub:status`, `hub:doctor`,
> `hub:telemetry`, `hub:alerts`, `hub:backup`, `hub:vector`, `hub:agent-up`,
> `hub:agentsview-offload`) live in `ray-manaloto/pc-hub`; run them from that
> checkout. `hub:mac-pull-key`, `hub:embed` and `hub:sync-clients` remain in
> dotfiles-v2.

Read the upstream [configuration][cfg], [semantic search][ss] and
[index internals][ssi] before lifting the `held-agentsview` upgrade hold.

## Upgrade the archive once

1. Compare `mise run agentsview:status` on pc with the pin and the running
   systemd unit. Finish active embedding work first. A paused scratch build
   refuses to resume under a different binary. Coordinate with maintenance.
2. Prove the old binary can read a **restored cold copy** before allowing a new
   writer. Stop `dev.mise.agentsview-hub.service` with `systemctl --user`,
   verify all writers have exited and take a private snapshot of the whole
   data directory, including config, SQLite side files, `assets/`, vectors and
   remote mirrors. Keep matching source roots, binaries and unit definitions.
   `hub:backup` covers observability. Test the copy in isolation, with no
   network, automatic pulls, live paths or maintenance. Compare file digests,
   SQLite integrity and session/message counts with the originals.
3. Prepare the Mac SSH source first, then pc, then the HTTP and MCP clients.
   Both directions of the SSH protocol 2 pull passed the restricted gate.
   The archive changes from data version 228 to 240. An older writer refuses
   the new data. Install the matching pc-hub version guard before `hub:up`,
   which also restarts services. Start the hub through its user unit so it
   retains its port, URL and base path. Let the automatic parser upgrade finish.
4. Check installed and running versions, import counts, pull health, a known
   session and `agentsview index embeddings list --json` on pc. Run
   `mise run bootstrap:skills` on clients and restart long-lived MCP sessions.
   To roll back, stop all writers again, keep the failed directory separate
   and restore the complete old snapshot **with** its original pin and config.
   Reconcile changes since the snapshot before resuming scheduled jobs.

## No local server on a Mac

The pc hub is the only AgentsView server. A plain CLI read starts a persistent
local daemon (`agentsview serve` on `127.0.0.1:8080`, `idle_timeout` 0) unless
`AGENTSVIEW_NO_DAEMON=1` is set, and that daemon keeps running and re-syncing
on the Mac indefinitely. `hub:sync-clients` writes that variable into
`~/.config/agentsview/env.sh`, which the wrapper sources. The
`agentsview-pc-only` doctor check fails on a Mac when a local server runs (a
`serve` / `daemon start` process, or a `~/.agentsview/daemon.<pid>.json` whose
PID is still agentsview) or when `env.sh` lacks the variable. It skips on CI and
in repo scope. Stop a stray server with `agentsview daemon stop`.

## Read from the right archive

The wrapper resolves the global pin from the home directory. It translates
the managed `AGENTSVIEW_SERVER` and token-file settings to AgentsView's
[default remote][cfg-reads] on supported reads. The CLI handles `--local`,
`--server` and `--pg`. Supply the matching credential for an explicit server.
`--local` selects the current machine and can fail if it has no daemon.
Use the local maintenance tasks for archive writes. Watch, friction, `why`
and some writes still need explicit flags. So does `skills install` when
refreshing the endpoint in an already installed finding-history skill.

- On the daemon's machine, use `agentsview project resolve --local --json` and pass
  the returned `project_key` to `session list` or `session search` with
  `--project-key`. This accounts for linked Git worktrees. From a different
  machine, reuse a key resolved on pc. `project list` may only show names and
  counts. `file history PATH` reads the local archive and matches paths
  lexically. Calls record attempts.
- In the full [MCP profile][mcp], use `get_recent_reads` and `get_recent_edits`
  for a path (daemon API 77+). Migrate edit consumers from `edit_count`,
  `edits`, `edits_truncated`, `last_edited_at` to `call_count`, `calls`,
  `calls_truncated`, `last_activity_at`. Use `get_session_commits`,
  `get_commit_sessions` and `get_skill_usage` to follow recorded links.
  `search_content` accepts `sources: ["tool_result"]` for tool outputs.
- Pass a search hit's `transcript_revision` as `expected_revision` to
  `get_messages`. Repeat the search on `source_changed`. Finish a long
  message with `body_cursor` before following `next_from`. For dialogue,
  set `text_mode: "visible"` and skip `visible_text_unavailable` gaps, which
  may contain stored text. Keep image bytes and exports private. `--images`
  on conversation exports includes metadata.
- For per-machine totals use [hourly usage][hourly] with `machine` and a
  window of at most 31 days. On pc, `agentsview export day --schema-version 10
  --by-machine YYYY-MM-DD` attributes shared UTC time buckets to sessions.
  Keep the existing schema for consumers that have not migrated.

## Remote sync (the Mac pull)

The hub pulls the Mac's sessions through an `[[remote_hosts]]` entry with
`transport = "ssh"` ([Remote Hosts][cfg-remote]). `hub:mac-pull-key` sets up
the restricted key and ssh alias; `hub:up --mac-ssh <alias>` writes the entry.

- **The key runs only AgentsView's sync commands (#218).** The Mac's `authorized_keys`
  line is `command="<~/.config/mise/assets/agentsview/pull-gate.sh>",from="<hub IP>",restrict <key>`.
  The gate rebuilds, from the upstream templates ([`provision.go`][src-provision],
  [`source.go`][src-serve]), the only scripts the ssh transport sends as `sh -c '...'`
  and runs them only on exact equality: the probe (up to four binary identities) and
  `serve --op targets|manifest|archive|origin-metadata` for the cached or PATH binary. The install
  script (which unpacks and runs an uploaded binary) and everything else exit 77 with a
  `refused` line on stderr. The Mac must therefore keep `agentsview` on its <!-- env-policy: ok the hub binary lives on one machine, a mechanism -->
  non-interactive `PATH` with a matching protocol version; the probe prefers it to an
  upload. If a hub upgrade ever needs a fresh upload, install that binary on the Mac
  yourself, then re-pull. After editing the templates for a new AgentsView version,
  re-run `tests/test_pull_gate.py`, which holds the exact strings. Recheck both upstream
  functions on every bump, including the cached-binary branch. `hub:mac-pull-key`
  refuses to run until the gate is deployed (land the repo first) and proves the probe
  passes and `echo PWNED` is refused.
- **`hub:up` wires the pull by itself.** With no `--mac-ssh` and no Mac entry on the
  hub yet, it uses the default `agentsview-mac` alias when `hub:mac-pull-key` has
  installed it. An existing entry is left alone, and a custom `--alias` still needs
  `--mac-ssh <alias>`. A failed SSH probe stops `hub:up`. The Mac
  runs no server (`AGENTSVIEW_NO_DAEMON=1`), so the pull is how new Mac sessions reach the hub.
- **Select roots at the SSH source.** The Mac host's [mise merge][mac-source]
  sets `agents.gemini.dirs = []` to exclude Gemini CLI (#1132). Antigravity and
  Antigravity CLI keep their own roots. Check for a `GEMINI_DIR` override or
  explicit extra sources if a root returns. `disabled_agents` governs
  [local discovery][cfg-disable]. After a successful pull, verify both agy
  providers still have sessions and run the `agentsview-mirror-credentials`
  doctor check on pc. It examines names only. Investigate a failure privately.
- **`[agents.opencode] homes` fails the whole pull.** OpenCode does not support
  alternate homes ([Alternate Agent Homes][cfg-homes]), and the config loader
  rejects it with `agents.opencode.homes: provider does not support alternate
  homes` ([`agent_directories.go`][src-homes]).
- **The remote side reads its own `config.toml`.** One invalid key in the Mac's
  `~/.agentsview/config.toml` fails that host's pull from the hub.
- **Check the import summary.** A pull logs `phase=targets` and a
  [delta-import line][src-delta]. An explicit [failure][src-failed] or
  `scheduled remote sync mac:` can follow. Ignore
  `retained(aborted-before-processing)`. Treat `failed>0` or
  `journal_outcome=retained(processing-failures)` as partial even on exit 0.
  Compare `debug.log.1` and `debug.log` with the Mac row of `hub:status`.
- **Separate transfers from parsing.** In [#5014][i5014], changing a Claude
  memory note can make the importer read every transcript for that provider.
  Compare `pending_paths`, `fallback_providers`, `fallback_sources`,
  `files_processed` and `processing_duration` across completed imports. SQLite
  can create `-wal` and `-shm` in the pc mirror. Their removal alone produced
  exact skips in an idle replay. Leave these files intact to preserve committed
  writes. If full reads occupy the interval, a longer `--mac-interval` lowers
  the number of imports at the cost of older results. An existing host entry
  needs an explicit `--mac-ssh` selection to change its interval.

## Antigravity (agy) sessions

The hub indexes `antigravity-cli` sessions (`agentsview session list --agent
antigravity-cli` returns them; #90 is closed), but not `brain/` artifacts or
conversations not yet synced. When `agentsview session search` misses a
decision made only in agy, agents run the `agy-history-fallback` skill
([`SKILL.md`](../unix/home/.agents/skills/agy-history-fallback/SKILL.md)), which
searches `~/.gemini/antigravity-cli/conversations/` and `brain/` on each
machine. `mise doctor project` runs its `--self-check` (`agy-history-fallback`).

## Semantic search (embeddings)

`hub:vector --enable` applies the tracked recipe
[`semantic-search.toml`](../unix/home/.config/mise/assets/agentsview/semantic-search.toml):
`qwen3-embedding:0.6b` (1024 dimensions) served by the hub's loopback Ollama
(`dev.mise.ollama-hub.service`, `127.0.0.1:11434`).

- **Edits settle for two minutes.** The recipe embeds new messages on the
  first build. A change to indexed text resets `[vector.embed] settle_after`.
  Semantic search omits that message until a build after the quiet period.
  Use lexical search meanwhile. Settling schedules no job. If sync stays
  quiet, the next build may be the 24-hour backstop. Zero restores immediate
  updates. Full rebuilds, repairs and Recall ignore the delay.
- **The index lives in the data dir.** `vectors.db` sits beside `sessions.db`
  ([Storage layout][ssi-storage]), so it moves with a data-dir cutover. Build the
  index in the archive that will become live; an index built elsewhere is
  stranded.
- **A resync keeps it.** A parser-change resync swaps `sessions.db` only;
  unchanged documents keep their vectors ([Storage layout][ssi-storage]).
- **An upgrade can wipe it.** When `mirror_schema_version` changes (DDL shape
  or document identity), the next writable open drops every mirror table and
  the next build starts from scratch ([Mirror schema versioning][ssi-mirror]).
  A full build on pc's GTX 1660 SUPER takes about 25 to 32 hours (2.3 to 2.9
  chunks/s over about 262k chunks). Read release notes for vector changes
  before bumping AgentsView.
- **Config changes can re-embed.** `model`, `dimension`, `max_input_chars`,
  `query_prefix` and the other fingerprint inputs create a new generation
  ([Generations and fingerprints][ssi-gen]). Server transport settings
  (`endpoint`, `batch_size`, `concurrency`, `timeout`) do not.
- **`index embeddings build` needs a running daemon** for the same data dir.
- **`hub:up` can restart Ollama.** Avoid it during a long build.

### Long builds: size the watchdog from a measured rate

The 2026-11-27 build ran as transient `systemd-run --user` units (a scratch
`agentsview serve` plus `index embeddings build`) with a `RuntimeMaxSec`
watchdog. The cap came from a benchmark, and the benchmark was wrong:

- **A small sample overstates the rate.** 847 chunks gave 2.3 chunks/s, so the
  cap was set to 60h for a ~32h estimate. The full build ran at 1.5 chunks/s
  after 1.5h, 1.07 after 2.2h and 1.42 after 5.2h. Chunk length varies across
  sessions, so the rate swings for hours.

- **Measure first, then cap.** Prefix each progress line with `date +%s`, let
  the build run at least an hour, then project the remaining time from that
  rate. Set `RuntimeMaxSec` to at least twice the projection.

- **Raise the cap live with a drop-in.** On systemd 262,
  `systemctl --user set-property <unit> RuntimeMaxSec=...` is refused
  (`Cannot set property RuntimeMaxUSec`). A drop-in works on a running
  transient unit, keeping the same PID:

  ```sh
  mkdir -p ~/.config/systemd/user/<unit>.service.d
  printf '[Service]\nRuntimeMaxSec=96h\n' \
    > ~/.config/systemd/user/<unit>.service.d/runtime-max.conf
  systemctl --user daemon-reload
  systemctl --user show <unit> -p RuntimeMaxUSec -p DropInPaths
  ```

  Raise both units, the daemon and the build, because the build needs the
  daemon. Remove the drop-ins once the units have exited.

### Pausing a long build

A build runs as two transient user units that `embed-build.sh` starts with
`systemd-run`: `av-embed-daemon.service`, a second `agentsview serve` on
`127.0.0.1:8099` over the scratch data dir `~/dev/tmp/agentsview-rebuild`, and
`av-embed-build.service`, the `agentsview index embeddings build` client that
talks to it. That 8099 server is not a stray copy of the hub on 8082: killing it
breaks the build. Find either by its cgroup (`/proc/<pid>/cgroup`) and stop
both only through `hub:embed pause`.

Pause the build before `pc:sync`, an omarchy update, a reboot or anything else
that needs the GPU. Resume it afterwards:

```sh
mise run hub:embed pause     # stop the build, then its daemon; Ollama keeps running
mise run hub:embed status    # units, progress of the current run, PAUSED marker, GPU
mise run hub:embed resume    # restart both units, then check the run picked up where it stopped
```

- **Pausing keeps the work.** The daemon writes each document's vectors to
  `vectors.db` as it finishes. A plain `index embeddings build` (no
  `--full-rebuild`) fills only what the building generation is missing, so a
  pause loses at most the batch in flight. The real binary has done this once:
  on 2026-11-27 a `timeout`-killed benchmark build and its daemon were stopped,
  a new daemon and build started on the same data dir, and generation 1
  carried on with a total 945 chunks smaller. The task did the same on
  2026-11-28: it paused at 74,357 of 261,665 chunks, ran `pc:sync`, and the
  resumed run reported 187,311 chunks to embed, against 187,308 left at the
  pause.

- **The daemon does the embedding.** `index embeddings build` proxies to the
  daemon over HTTP, and the daemon holds `vectors.write.lock` and the Ollama
  connection. So pause works whenever the daemon is up, even if the build unit
  has died, and stops both units. Reads in the task set `AGENTSVIEW_NO_DAEMON=1`,
  so they never start a stray daemon.

- **Resume waits for the daemon to be discoverable.** `index embeddings list`
  answers from the local archive even without a daemon, so it is no readiness
  probe. A build started too early exits with `no reachable local agentsview
  daemon found`. Resume waits up to 180s for the unit's main process to write
  its `daemon.<pid>.json` record (so a stale record from an old pid never
  counts), and for any HTTP answer on the port. The API answers `401` without
  the daemon's token, and that still proves it is listening.

- **`status` shows overall progress across pauses.** Each run's total is what
  was still missing. So the overall figure is the first run's total minus what
  the current run still has to embed, and `complete: yes` means the current
  run's chunks reached its total. Judge the end of a build by that, not by
  `BUILD-EXIT`.

- **Pause** writes `embed-pause.json` to the data dir: the agentsview version,
  the generations and the last progress line. It takes a reflink snapshot of
  `vectors.db` and its `-wal` and `-shm` files into `paused-snapshot/`, and
  appends an `EMBED-PAUSED` line to `build-progress.log`. It refuses when the
  running units belong to another data dir, because the unit names are global.
  It warns if anything still holds `vectors.db` after the stop. The state
  records `snapshot_complete` only after every copy succeeds. A pause
  interrupted before that is finished by the next `pause`, and `resume` refuses
  until it is. A lock file
  keeps two pause or resume runs on one data dir apart.

- **Resume refuses** in three cases:
  - the agentsview version changed;
  - a known generation is gone or has a new fingerprint;
  - a new generation appeared. A config change cuts a new one and keeps the
    old one listed.

  It starts the build without `--yes`, so a build that wants to confirm a full
  rebuild fails instead. It then checks the new run's first progress line. If
  the new total exceeds what was left by more than half of the done chunks
  (or 1% of the old total, whichever is larger), it
  treats the index as reset. Every refusal or failed start stops both units and
  keeps the pause state, so you can retry `resume`. A build that exits 0 at
  once, with no generation missing documents, means nothing was left to
  embed, and resume reports it as done.

- **Restore from the snapshot** only after a refusal says the index reset.
  With both units stopped, copy the three `paused-snapshot/vectors.db*` files
  back over the data dir's, then run `resume` again.

- **The watchdog comes from the drop-in when one exists.** A drop-in under
  `~/.config/systemd/user/<unit>.service.d/` overrides `--runtime-max` for the
  restarted unit, and resume prints the effective value.

- **systemd expands `${NAME}` in `ExecStart`.** It emptied the first build's
  `${PIPESTATUS[0]}`, so that run's final `BUILD-EXIT` line has no exit code;
  judge it by chunks done against the total. Units that resume starts record
  the code through `pipefail` and `$rc`.

- **Rehearse it without the GPU.** `EMBED_UNIT_PREFIX` and `EMBED_AV` point the
  remote script, `assets/agentsview/embed-build.sh`, at throwaway units and a
  stub `agentsview`.

## Watching upstream

Upstream fixes including [#5014][i5014] are tracked in
`assets/watched-issues.json`. `mise run deps:watch [--write]` queries GitHub
(`gh api`, no LLM), and the warn-only `stale-workaround` doctor check flags a
workaround once the pinned release carries the fix.

[pin]: ../unix/home/.config/mise/config.toml
[mac-source]: ../unix/home/.config/mise/assets/agentsview/mac-source.toml
[cfg-reads]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/configuration.md#default-remote-reads
[mcp]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/mcp.md
[hourly]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/token-usage.md#hourly-usage-api
[cfg]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/configuration.md
[cfg-remote]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/configuration.md#remote-hosts
[cfg-disable]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/configuration.md#disabling-session-providers
[cfg-homes]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/configuration.md#alternate-agent-homes
[ss]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/semantic-search.md
[ssi]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/semantic-search-internals.md
[ssi-storage]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/semantic-search-internals.md#storage-layout
[ssi-mirror]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/semantic-search-internals.md#mirror-schema-versioning
[ssi-gen]: https://github.com/kenn-io/agentsview/blob/v0.53.0/docs/semantic-search-internals.md#generations-and-fingerprints
[src-homes]: https://github.com/kenn-io/agentsview/blob/v0.53.0/internal/config/agent_directories.go#L58
[src-provision]: https://github.com/kenn-io/agentsview/blob/v0.53.0/internal/sshremote/provision.go#L67
[src-serve]: https://github.com/kenn-io/agentsview/blob/v0.53.0/internal/sshremote/source.go#L97
[src-delta]: https://github.com/kenn-io/agentsview/blob/v0.53.0/internal/remotesync/prepare.go#L706
[src-failed]: https://github.com/kenn-io/agentsview/blob/v0.53.0/cmd/agentsview/sync.go#L604
[i5014]: https://github.com/kenn-io/agentsview/issues/5014
