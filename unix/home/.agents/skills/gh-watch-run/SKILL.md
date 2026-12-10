---
name: gh-watch-run
description: Watch one GitHub Actions workflow run to completion with `mise run gh:watch-run`, using GitHub event streams when the run belongs to an open pull request and polling otherwise. Reports exact job and step progress, elapsed times, and bounded log tails. Use to monitor, follow, babysit, diagnose, wait for, or report a long Actions run without launching repeated watchers.
metadata:
  upstream-kind: original
---

# GH Watch Run

One command attaches one watcher to one run:

```bash
mise run gh:watch-run --run-id RUN_ID [--repo [HOST/]OWNER/REPO] [options]
```

The task wraps `scripts/watch-run.sh` in this skill. Launch it once as an ongoing command session and
wait on that session until it exits; waiting on the process is not API polling. Never wrap it in
another loop or start a second watcher for the same run. Interrupting it does not cancel the run;
relaunch once if needed.

## Completion authority

Native `gh run watch` decides the exit status in every mode. Its redraws are captured and only a
bounded tail is printed. Mode, probes, and heartbeats only surface information earlier.

## Modes

The first output line names the mode: `watch mode: <mode> (<reason>)`.

| Mode | Chosen when | Transition detection |
| --- | --- | --- |
| `events` | `--mode auto` (default) and the run's head commit is the head of an open same-repository pull request on github.com and `gh event listen` exists | `gh event listen` on the PR for `check_suite.status.changed` and `head.changed`, with `--follow` |
| `polling` | no open PR (push, `workflow_dispatch`, fork run, closed PR), other host, no `gh event listen`, or `--mode poll` | `run-progress.py` every `--probe-every` seconds (default 60), silent when state is unchanged |
| `native only` | `--no-progress` | none |

`--mode events` exits 69 when events are impossible, instead of falling back.

In `events` mode each event means "something changed", nothing more. The script re-reads the run and
job state after every event and prints only when it changed. GitHub may deliver an event more than
once, so a repeated event id is skipped. Events are not replayed; the script reads state once at
start and again at every event and heartbeat. If the stream ends, the script prints
`event stream ended` and switches to polling.

Event streams carry no workflow-run, job, or step events. A check-suite event fires only when a whole
suite completes. Step-level detail therefore comes from the heartbeat in every mode.

## Heartbeat

Every `--progress-every` seconds (default 300, minimum 60) the script prints the active job and step,
elapsed time, the next step, resource signals, and the newest bounded log lines of active jobs.
The final snapshot also includes unsuccessful jobs. In a one-off snapshot, explicit
`--job-id` arguments override `--active-only` so a completed job can be inspected by ID.

Read these rules before acting on a snapshot:

- `gh run view` and the jobs API status and conclusion are authoritative. Log tails are hints.
  Wait for an explicit terminal conclusion or the GitHub timeout before cancelling, calling a run
  stalled, or dispatching a replacement.
- GitHub rarely publishes a log for a running job. A partial log carries its newest timestamp and
  age; it can lag the live job by many minutes. A completed job's tail is never live output.
- A completed job may still list an `in_progress` step. Trust the job conclusion.
- A resource signal (`no space left on device`, `disk quota exceeded`, out-of-memory) is early
  evidence. Report the job and the matching line, inspect the failed log, and begin a contained fix
  without waiting for unrelated parallel jobs.
- `startedAt` of a run can precede its first job by hours of queueing. Report queue wait apart
  from execution time.

## Options

- `--run-id ID` (required), `--repo [HOST/]OWNER/REPO`.
- `--mode auto|events|poll`, default `auto`.
- `--interval SECONDS`: native refresh, default 30.
- `--probe-every SECONDS`: polling transitions, default 60, minimum 15.
- `--progress-every SECONDS`: heartbeat, default 300, minimum 60. `--no-progress` disables probes,
  events, and heartbeats.
- `--tail-lines N` (20), `--native-tail-lines N` (20), `--max-line-chars N` (300); 0 disables each.
- `--compact` (default) or `--all-steps`.
- `--exit-status` (default) or `--no-exit-status`.
- `--show-failed-logs`: one bounded failed-log tail after a failed run; needs `--exit-status`.

## One snapshot without a watcher

```bash
python3 -I -B scripts/run-progress.py --run-id RUN_ID [--repo OWNER/REPO] [--tail-lines 20] [--job-id JOB_ID]
```

`scripts/find-pr.py --run-id RUN_ID [--repo OWNER/REPO]` prints the open PR URL for the run, or nothing,
and says why on stderr. `gh run view --json` has no pull-request field, so it reads the REST run
and the PRs containing the head commit; fork PRs are skipped, and read failures are named in the reason.

## Auth

`gh run watch` cannot use a fine-grained PAT because `checks:read` is unavailable. Keep the caller's
authentication; never print, inspect, or replace credentials. Event streams work on github.com only,
need a subscription (24 hour expiry, limited per account), and are a gh preview feature.

## Tests

`tests/test_gh_watch_run.py` in dotfiles-v2 covers PR lookup (fork, stale stub, API failure, host), mode selection, event
de-duplication, listener cleanup, and the polling fallback against a fake `gh`.
