# Finding stuck work

`mise run fleet:stuck` lists own work that GitHub lacks or that does not move there (#1825). It runs on the Mac,
which reaches pc, all guests and the VM. It only reads, needs no AI, and prints one JSON report.

| Kind | Meaning |
| --- | --- |
| `PR-BEHIND` | A machine has commits that its open pull request lacks, so GitHub may show an old version as green. Another open pull request of a stack may have them. Compare both before you upload |
| `UNPUBLISHED` | Commits that GitHub lacks, on a branch or detached head without an open pull request |
| `NO-PR` | GitHub has the commits, but no open pull request contains them, for example after one was closed. This is also the kind of an old copy after a force-push: GitHub's commit times say which of two versions is newer |
| `PR-IDLE` | An open pull request is green and nobody merges it |

Work counts once its last commit is a day old. `shipkit worktree audit --json` finds the commits, and leaves out
branches whose content main already has. GitHub is then asked for each remaining commit, so an old fetch that
still says "pushed" cannot mislead. Only the number of missing commits comes from the last fetch of that
checkout.
The projects are those in `docker/ubuntu/guest-ports.json`, without archived ones.

The exit code is 1 for flagged work, 2 when nothing is flagged but a source is unknown, and 0 otherwise.
`unknown` names every machine, checkout or project that could not be read, such as a stopped guest, the VM
when it is off, or a removed guest, because its volume stays. That one is listed until its last seen work is
merged or finally decided. An unknown source is never a sign that all is well there.

## Waiting and settled work

A decision covers one commit. Put it into any `*.json` file in `~/.local/state/dotfiles-v2/fleet-stuck/records/`:

```json
[{ "project": "shipkit", "head": "<40 characters>", "reason": "waits for the release", "until_unix_ns": 1800000000000000000 }]
```

The report still lists the work, with the reason in `waiting`. It is flagged again after `until_unix_ns`, or
when somebody adds a commit. Leave the time out only for a final decision. The files stay on the machine,
because they can name private projects. An invalid file stops the check.

## Who hears of it

The Mac's `global/fleet-stuck` pitchfork job runs `mise run fleet:stuck --scheduled` every hour.

- **Board:** each flagged case gets one task in `work/<project>`, assigned to `lead`. The task is canceled, with
  the reason, once somebody recorded a decision or the case is gone. While a machine does not answer, the job
  counts the copies that it last saw there, so a merge or a decision still settles them, and they are flagged
  again when the decision runs out. A project that GitHub did not answer for keeps its tasks. A new commit makes
  a new case.
- **Alarm:** the lead's listener of [fleet:watch](fleet-watch.md#receiving-stalled-session-alarms) gets one line
  when there is a new case, and once a day while any is open. It names the new cases first, as many as fit.

`~/.local/state/dotfiles-v2/fleet-stuck/run.json` records what arrived, so a run that was cut off, or that found
no listener or no board, is made up for by the next one. It also names private projects. If it or a record is
invalid the job stops, and `mise run fleet:stuck` shows which record. The doctor check `fleet-stuck-last-run`
fails after twelve hours without a run. It warns while something has not arrived or a source is unknown. An
unknown source alone raises no task and no alarm.

## Not covered yet

Only checkouts below `ROOTS` in `unix/home/.config/mise/lib/fleet/stuck_read.py` are searched, with their linked
worktrees wherever these are. Clones elsewhere, such as test clones in `~/dev/tmp`, appear neither as cases nor
as unknown. A checkout without an `origin` is skipped as well, because nothing ties it to a project. Branches
that exist only on GitHub, without a copy on a machine or a pull request, are missing too.

Stashes, changes that were never committed, and GitHub's "blocked by" follow in later steps of #1825.
