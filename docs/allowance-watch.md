# Allowance watch: noticing that an AI ran out or came back

The pitchfork job `allowance-watch` (`unix/home/.config/pitchfork/config.toml`, Mac host) runs `mise run allowance:watch`
every 15 minutes. It reads `env:quota` for Claude, Codex and agy, which uses no AI tokens, and compares the percentage left
with the stored reading. Reset times are shown but never compared: on an unused window they move by themselves. Code:
`tasks/py/allowance_watch.py`.

| Change | Event | Message to the owner |
|---|---|---|
| ran out, is back (the yes or no of `env:quota`) | yes | yes |
| got a saved reset | yes | yes |
| has a saved reset that expires within 48 hours | yes | yes, once per reset |
| was refilled (a weekly percentage rose by 10 points or more above its lowest value) | yes | no |

- After a change it waits 2 minutes and reads again. Only a change that both readings show counts; one that
  only the second shows is told at the next run and holds back no other.
- A failed reading, and numbers older than 5 minutes (Claude repeats saved ones when its server is away), change nothing.
  Fresh numbers count even when the answer is `unknown`, for example under 5% left.
  A count of saved resets counts even without a percentage.
- The state is `~/.local/state/dotfiles-v2/notices/allowance.json`. `--dry-run` prints the changes and stores nothing.
  Only a missing file counts as a first run. A damaged or unreadable one is kept, because a message may wait in it: each run
  fails and the doctor row is red until someone repairs it or moves it away.
- A message that did not reach the phone stays in that file and goes out at the next run. When the Mac already showed it
  as a notification, later runs try only the phone.
- Do not run it, or `env:quota` in a loop, more often than every 15 minutes: Claude blocks frequent readers.
- The doctor check `allowance-watch-job` fails when the job is not loaded, when there was no reading for 12 hours, or while a
  message is waiting. One AI without a reading only warns.

## Resuming Antigravity and Codex streams

After a confirmed `is back`, the watcher checks verified `agents:launch` records against live terminals and worktrees.
It presses only Esc on the matching quota menu and sends `continue` only after seeing the quota warning and an empty prompt.
Reviewers go first, with 20 seconds between sends. Below 15% on either window or under `gate:slot` pressure,
the watcher waits for a fresh reading on a later run. On the Mac, preview a return with `mise run allowance:watch --dry-run`.
An unchanged allowance with no pending return produces no resume actions.

The latest launch at the terminal address must name its harness. Older entries without one are skipped.
A blank or incomplete screen keeps the return pending until the next reading, without repeating the notification.

Codex must show its usage-limit notice. An offer to switch models can appear before the limit, so the offer alone
never triggers Esc. After dismissal the watcher checks the notice again and requires both the normal placeholder
and the [empty composer's shortcuts hint](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/tui/src/bottom_pane/chat_composer.rs#L4790-L4793).
It leaves drafts, other dialogs and unfamiliar layouts alone. A Codex return and an Antigravity model group
return are separate even if both use a GPT model.

Claude Code [continues automatically by default](https://code.claude.com/docs/en/interactive-mode#wait-for-a-usage-limit-to-reset).
Esc cancels its wait. The watcher sends Claude Code no input, preserving cancellations and opt-outs.
If the reset is more than 24 hours away, Claude Code can offer a manual wait via `/rate-limit-options`.

## Claude's saved resets

Claude Code has no command that lists them without a dialog (anthropics/claude-code#108851), so `env:quota` reports
`saved_resets: "unknown"` for Claude, and no notice comes when one appears or is about to expire. When Claude runs out, the message
says where to look: Limit resets at claude.ai, Settings > Usage. Codex reports its saved resets with their expiry.

## Waiting for a change

A lead starts this on the Mac host, where the events are written, as a background command of its harness. It uses no tokens while it waits, ends at the next event and prints it:

```bash
mise run allowance:wait
```

Start it again after each event with `--after <id>` (the `id` of the event just handled), so that an event written in between
counts too. Other subscribers use the event type `dev.dotfiles-v2.allowance.changed` (`tasks/py/event_source.py`).
