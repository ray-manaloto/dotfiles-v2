# Watching agent tabs

Run `mise run fleet:watch --once --json` for a snapshot. Run `mise run fleet:watch`
or pass `--follow` for a stream of JSON events. Follow mode subscribes to
`hc events --json` and watches agent screens with `hc attach --observe`.
It coalesces screen changes for five seconds before reading the changed
terminal's rendered text. Every two minutes it checks Git, GitHub, queue
files, process metadata and screens without a live observer (including its
own terminal). A disconnected fact stream exits with a diagnostic.
Leave it running to detect a working screen that stays unchanged for 20 minutes.

## Scheduled scans

Every five minutes the Mac's `global/fleet-watch` pitchfork job and pc's
`dev.mise.fleet-watch-timer.timer` each run `mise run fleet:watch --scheduled`.
Each scans the local Herdr tabs and Docker guests. The scan filters peer
addresses before reading tab details or screens. It skips Git and the
delivery inbox. It queries GitHub only to verify an explicit PR wait.
Guests and the VM skip this mode. One scan runs at a time.

The first scan can report a blocked prompt. Every later scan reports it
again until it is gone, so a menu that survives `esc` stays in the log.
`--follow` prints a finding once, when it starts. The 20-minute stall rule
compares screen fingerprints across scans. A screen change, a replacement
session or a gap over ten minutes starts the clock again. A failed or
malformed `hc ls` leaves the time of the last observation unchanged. The private
file `~/.local/state/dotfiles-v2/fleet-watch/<mac|pc>.json` stores screen
fingerprints, times, completion status and alarm receipts by tab ID.
The service log lists event kinds,
tab IDs and queue names, with short commit IDs for D24 requests. Each error
names the affected source and gives a short reason. Raw command output,
paths and queue contents stay out of the log. Use
`--once --json` interactively for details.

After merge, let the Mac sync its pitchfork config. The
[supervisor reads new cron jobs on its next schedule check](https://github.com/jdx/pitchfork/blob/v2.41.0/src/supervisor/watchers.rs#L993-L1008).
If its version is stale, use `mise -C ~ run host:pitchfork-refresh` as
described in [Refreshing the supervisor](mise-services.md#refreshing-the-supervisor).
After `pc:sync` has updated pc's checkout, preview `mise run pc:apply-system`
and apply the user units with `mise run pc:apply-system --apply`.

Run `mise run doctor:explain fleet-watch-last-run` or
`mise run fleet:watch --check` to check the last scan without starting one.
When no scan exists on first deployment, the check records the first check
time atomically and warns for up to ten minutes. Concurrent or repeated
checks cannot extend the window. A missing scan then fails. An unreadable, future-dated,
incomplete or over-ten-minute-old scan fails immediately. A waiting
permission prompt is a successful observation. A failed source makes the
scan partial.

| Host | Inspect the job | Read recent findings |
| --- | --- | --- |
| Mac | `pitchfork list --json` | `pitchfork logs global/fleet-watch --since 10min` |
| pc | `systemctl --user status dev.mise.fleet-watch-timer.timer` | `journalctl --user -u dev.mise.fleet-watch.service --since '10 minutes ago' --no-pager` |

Each tab has a Herdr address and name, harness status, session identifier,
context percentage, seconds since its reported status changed, and local
worktree and PR heads when available. The Codex percentage is context left.
The Antigravity and Claude percentages are context used. Remote filesystem fields are null.
Claude sessions launched with `claude --name <tab-name>` appear under that name
in `ListAgents`. Codex and Antigravity expose conversation identifiers.

GitHub events concern this checkout's repository. Check the head of a green
PR against the listed worktrees before asking the lead to merge. Check the
snapshot's `errors` for unavailable sources. A partial snapshot exits with code 2.
Follow mode reports these errors on stderr. A landing requires a standalone
landing report and a merged PR whose head matches the worktree.
The watcher reads local state, agent screens, GitHub metadata and review queues.
It never sends input to a tab, closes a menu or restarts a session.

## Receiving stalled session alarms

In the lead's Claude Code session, start one foreground command per host
with the [Monitor tool](https://code.claude.com/docs/en/tools-reference#monitor-tool).
Monitor forwards each output line to the session. Use a 30-minute timeout
and start the command again when it ends. Run both from the Mac's
dotfiles-v2 checkout.

```sh
mise run -q fleet:watch --listen
mise run -q fleet:watch --listen-pc
```

Each listener holds a private local socket until nobody reads its output
any more. It acknowledges a line after flushing it to Monitor. This confirms
the handoff to the output stream. It cannot confirm that a human read it.
Typing into the focused Herdr view could send the alarm to the wrong
conversation.

`--listen-pc` starts the listener on pc over ssh and confirms each line back
to it after printing it. An open ssh connection alone proves nothing: it
survives for minutes when the Mac sleeps or loses its network. Without the
confirmation within ten seconds, pc counts the line as missed and its
listener ends. So a lost confirmation can show an alarm twice, but an alarm
that did not arrive is always sent again. After a failed connection or the
end of that listener, the command prints `ERROR the listener on pc ended`
and exits.

The scheduled scan sends `STANDS-STILL pc/t7 idle for 15 min` once when
the tab first qualifies. It repeats after two hours while the same stop
continues. A new Herdr status time starts a new stop. The clock survives
scanner restarts. A missing listener or acknowledgement leaves a pending
receipt. The next run logs `ERROR DELIVERY-MISS` and retries, reporting
the missed delivery even if the tab has resumed or Herdr is unavailable.
A temporary wait silences the alarm without resetting its reminder clock.
Missing status times for unexplained stops and failed allowance probes
for a wait in `parked.json` make the scan partial. A complete scan with
undelivered alarms makes `--check` warn. Restore the listener on that host.

### Exclusions and waits

On each host maintain `~/.local/state/dotfiles-v2/fleet-watch/parked.json`
as a private file. Replace it atomically. Both hosts can use the same
[file format](../schemas/fleet_watch_parking.schema.json). Use the local
Herdr ID prefixed with `mac/` or `pc/`. Put the lead's own tab and sessions
outside its responsibility in `others`. Update the IDs when tabs move.
Without this file the scan considers every watched local agent tab.

```json
{
  "others": ["mac/t1", "pc/t2"],
  "parked": [
    {"tab": "pc/t3", "reason": {"pr": "org/repo#12"}},
    {"tab": "mac/t4", "reason": {"quota": "codex"}},
    {"tab": "pc/t5", "reason": {"owner": "Which build?", "at": 1800000000}},
    {"tab": "pc/t6", "reason": {"until": 1800003600, "why": "Scheduled restart"}}
  ]
}
```

The scan checks each applicable reason again every run. One valid wait
is enough. Times are Unix seconds. The PR must still be open. A question
must have gone to the owner less than 24 hours ago. A timed wait must
end within the next six hours. "Finished" never counts as a reason.
An allowance wait requires every group to have a fresh reading below 5%
remaining from `env:quota`. Antigravity tabs get this check automatically.
Where it cannot run, as on pc, whose guests alone are signed in, they get
their alarm.
Claude uses an unexpired limiting window from the fresh statusline cache
to respect the [Claude probe interval](allowance-watch.md). A missing, stale
or invalid cache counts as a failed probe. An unreadable reason cannot silence
an alarm. Question text and reasons stay out of the log.

## What the watcher reports

The watcher follows Claude Code, Codex, Antigravity, OpenCode and ZCode.
It reads live dialogs and progress from the visible screen. At each full
snapshot it also checks up to 160 lines of recent Codex and Antigravity
output for diagnostics. It keeps that text in memory for the current
interval. An old menu, context bar or PR claim in history cannot trigger
a live finding.

Antigravity's quota menu, approval panel and command prompt can have
several rows of footer or status line errors below their controls. The
watcher looks back up to six rows for the controls and stops at newer activity.

| Event | Evidence |
| --- | --- |
| `QUOTA-MENU` | Antigravity's limit or credit menu and its close control, or Codex's offer to switch models, even when the tab says working |
| `USAGE-LIMIT` | Codex says that its usage limit is reached and has printed nothing since |
| `PERMISSION-REQUEST` | An Antigravity approval panel or command prompt with its controls, or a recognized question or choice in a blocked tab |
| `CODEX-CONFIG-DEPRECATED` | Codex reports its deprecated reasoning option |
| `HOOK-APPROVAL-REQUIRED`, `HOOK-FAILED`, `HOOK-FAILED-ERR2` | Changed plugin trust, a hook failure or a missing executable |
| `GUARD-UNAVAILABLE` | The command guard reports it has failed closed |
| `STATUSLINE-ERROR` | Antigravity reports a status line error |
| `CONTEXT-HIGH` | At most 15% left in Codex or at least 85% used in Antigravity or Claude |
| `STALL` | A working screen stays unchanged for 20 minutes without evidence of an active background test or wait |
| `STANDS-STILL` | Scheduled scan only. A watched local tab has been idle, done, stopped, blocked or in error for at least 15 minutes without a valid wait |
| `RESULT-UNCOLLECTED` | Herdr reports done for over 10 minutes. A question instead produces `WAITING-ON-DECISION`, as does a blocked tab without a recognized permission prompt |
| `CONTENT-CHECK-STOP` | A visible Codex notice says a content check stopped the request |
| `REVIEW-UNCLAIMED` | An outstanding request has waited at least 30 minutes for a reader |
| `REVIEW-RESULT-UNREAD` | The exact requester was already idle when the result arrived and has stayed idle |

The done time is a cue to check for a result. Herdr cannot tell whether the
lead already read it. Permission events include only a recognized question
or action, omitting command arguments and paths.

## Review queues

An outstanding unclaimed request emits `NEW-REVIEW-REQUEST` with its queue name.
Concurrent claims trigger a fresh queue read. Conflicting claims produce a partial snapshot.
The review queue lists ages in minutes and completed results in the past hour.
The oldest unclaimed request should be under 30 minutes. The pool needs
another reviewer when depth exceeds three times the live reviewer count.
That depth check applies to the local pool. Each guest has its own age
check, with an unknown reviewer count. A matching result closes a request
only in that queue.

For D24 requests the newest request time for the exact slug in each queue
supersedes older requests, even if a reader claimed or completed the newer
one. A late result does not replace a newer request. Withdrawals do not count.
The reader looks up `requester_tab` on the matching request or claim. The
tab ID or name must identify one watched tab on that host. A missing or
ambiguous match, an unknown idle time, or a status change at or after the
write leaves the result unflagged. The signal is a cue to check with the
requester. Herdr cannot confirm that someone read a file.

The Mac checks running `dotfiles-v2` containers on Docker Desktop and pc,
and the project containers on pc. On pc it checks local containers. A guest
checks its own queue. The watcher verifies the project label and reads
filenames, inodes, modification times and the requester of a completed
review as `dev` using the full container ID. The guest's system Python
extracts the tab field locally. Briefs and review text stay in the guest.
A new guest can have no queue yet. A failed inventory or read produces
a partial snapshot with results from the other queues.

A rollout can briefly pause several guests. When Docker rejects `exec`
because a guest is paused, the scheduled scan finishes the other queues,
waits 12 seconds once for the group and retries each paused guest by its
original full container ID. A failed retry still makes the scan partial.
Other Docker errors get no pause retry.

When `agent:send` encounters an owner dialog (exit 9), it copies the requested
message file into `~/.local/state/dotfiles-v2/agent-inbox/<target>/<timestamp>.md`
and reports `DELIVERY-DEFERRED`. The shepherd can deliver that file once the
dialog closes and remove it from the inbox after confirming receipt. It does so
whether the dialog was seen before the send or Herdr refused the paste.

## Claude Code targets and recreate gaps

`agent-send` never types into a Claude Code tab (exit 66). Typed text lands in
whichever view the Claude UI has focused, so a background-subagent transcript
view swallows a worker's report. Claude documents no way for a non-Claude
process to write to a session's main thread: `SendMessage` and the
`cc-socks` inbox socket are Claude-session-only (the wire format is not
documented), channels need a custom MCP server in research preview, and
`claude agents --json` and `claude logs` are read-only. A worker tab therefore
reports by pointer file: `agent-send <lead-or-shepherd-tab> --file <report>`
defers the file to `agent-inbox/<tab>/`, records a `claude_native` receipt, and
the shepherd (a Claude session) lists it with `agent-send --report` and relays
it to the lead with `SendMessage` (target names from `ListAgents`). A Claude
sender calls `SendMessage` directly. `--allow-claude-typing` overrides, only
when the target's main thread is known to be focused. After relaying, clear the
report row with `agent-send --cancel <id> --reason relayed`.

`--when-idle` also retries a target that is briefly `not_found` (a lock-step
guest recreate takes about 20 s). It backs off up to 15 s per step and
records a `gap` receipt, then `resumed` with `gap_seconds`. The gap never counts
toward the five-failure `gone` limit; the TTL ends the wait (exit 124). A plain
send without `--when-idle` still fails at once.

Every non-dry-run outcome also appends a receipt to
`~/.local/state/dotfiles-v2/agent-send/receipts.jsonl`. Each receipt holds the
send ID, outcome, timestamp, target, file and SHA-256. The SHA-256 covers the
file as it was when sent. The agent receives only the path and reads the file
later, so write a new file for changed instructions rather than editing one that
has already been sent. `agent-send --report`
lists the following, with each entry's age:

- sends still waiting under `--when-idle`;
- stranded sends, whose waiter exited without a receipt;
- refused or expired sends with no later delivery of the same file to the same
  target;
- the inbox entries.

Run the report when a lead tab ends, because a waiter started from it ends with
it.
