# Snapshot canary

`.github/workflows/snapshot-canary.yml` probes the Ubuntu snapshot service every 15 minutes from a
GitHub-hosted runner on `ubuntu-24.04` (amd64) and `ubuntu-24.04-arm` (arm64). Those runners share a network
with Image Build, so the probe sees what a build sees (D88-D92).

## What a probe does

`tasks/py/ci_snapshot_canary.py probe`:

1. Runs `apt-snapshot-preflight.sh` inside the Dockerfile's digest-pinned `ubuntu:26.10` image (the 24.04 host
   apt has no snapshot support).
2. Downloads one ~5 MB pool `.deb` from the pinned snapshot with `curl`, up to 3 attempts.
3. Appends one JSON record to an artifact and writes a job summary line.

| Verdict | Condition | Exit |
|---|---|---|
| pass | pre-flight ok, rate at or above 1 MB/s, first download succeeded | 0 |
| warn | rate under 1 MB/s, or the download needed a retry | 0 (warning annotation) |
| fail | rate under 250 kB/s, pre-flight failed, or 3 failed downloads in a row | 1 |
| error | the canary itself failed (docker pull, setup) | 1, not an upstream signal |

The probe makes no GitHub REST calls.

## Tracking issue

The `alert` job keeps one issue labelled `ci-health-canary`. A round fails when any architecture failed or
errored, or a record is missing. A failed round opens the issue or resets its streak; the issue closes after 3
consecutive healthy rounds. The streak lives in a hidden body marker, and each run makes at most 2 REST calls.

## Red-case proofs

Dispatch the workflow with `pin` set to an old snapshot id, or `fail_bps` set above the healthy rate (for
example `999999999`). Either gives a red probe. A dispatch with any override skips the alert job, so a proof never
moves the production streak; read the red probe record and job summary instead. Run `alert --dry-run` locally to
see the issue call it would make.

The workflow also runs as a probe-only self-test on pull requests that touch it; those runs never write issues.

## Notes

- A canary-side `error` (docker pull or setup failure) counts as a failed round, because the canary cannot vouch
  for the snapshot; its record names it as not an upstream signal.
- A round with a missing, unreadable or duplicate-arch record fails closed.
- `ubuntu-24.04-arm` is free only for public repositories, and GitHub disables scheduled workflows after 60 days
  without repository activity.
