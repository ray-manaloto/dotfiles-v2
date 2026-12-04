# Watching agent tabs

Run `mise run fleet:watch --once --json` for a snapshot. Run `mise run fleet:watch`
or pass `--follow` for a stream of JSON events. Follow mode subscribes to
`hc events --json` and watches agent screens with `hc attach --observe`.
It coalesces screen changes for five seconds before reading the changed
terminal's rendered text. Every two minutes it checks Git, GitHub, queue
files, process metadata and screens without a live observer (including its
own terminal). A disconnected fact stream exits with a diagnostic.
Leave it running to detect a working screen that stays unchanged for 20 minutes.

Each tab has a Herdr address and name, harness status, session identifier,
context percentage, seconds since its reported status changed, and local
worktree and PR heads when available. The Codex percentage is context left.
The Antigravity percentage is context used. Remote filesystem fields are null.
Claude sessions launched with `claude --name <tab-name>` appear under that name
in `ListAgents`. Codex and Antigravity expose conversation identifiers.

GitHub events concern this checkout's repository. Check the head of a green
PR against the listed worktrees before asking the lead to merge. Check the
snapshot's `errors` for unavailable sources. A partial snapshot exits with code 2.
Follow mode reports these errors on stderr. A landing requires a standalone
landing report and a merged PR whose head matches the worktree.
The watcher only reads local state, agent screens and GitHub metadata.

An outstanding unclaimed request emits `NEW-REVIEW-REQUEST` with its queue name.
Concurrent claims trigger a fresh queue read. Conflicting claims produce a partial snapshot.
The review queue lists ages in minutes and completed results in the past hour.
The oldest unclaimed request should be under 30 minutes. The pool needs
another reviewer when depth exceeds three times the live reviewer count.

When `agent:send` encounters an owner dialog (exit 9), it copies the requested
message file into `~/.local/state/dotfiles-v2/agent-inbox/<target>/<timestamp>.md`
and reports `DELIVERY-DEFERRED`. The shepherd can deliver that file once the
dialog closes and remove it from the inbox after confirming receipt. It does so
whether the dialog was seen before the send or Herdr refused the paste.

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
