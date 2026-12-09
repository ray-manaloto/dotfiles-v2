# Stream metrics

A queueing view of the shipping stream, starting with the land stage: how busy the
land operation is (`rho`), how long lands wait and take, and how much work is in
flight. This first increment instruments only `land.start`/`land.end`, emitted by
`pr:finish` around the merge + learn + `pr:land` section. Metrics are advisory:
they never gate a land (see "Pitfalls").

## Event log

Append-only JSONL at
`${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/events/stream-YYYYmmdd.jsonl`
(local date of the event), one JSON object per line, schema
`schemas/stream_event.schema.json` (generated model
`dotfiles_py.generated.stream_event_schema.StreamEvent`). The single writer is
`tasks/py/stream_record.py` (`mise run stream:record`): it validates the event,
takes an flock on the day file, assigns `seq = max(seq) + 1`, and appends.

| Field | Meaning |
|---|---|
| `schema_version` | Event schema version (1) |
| `ts` | Recorder-local nanosecond timestamp, `YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` |
| `seq` | Monotonic per day file, assigned under flock |
| `event` | `land.start` or `land.end` (this increment) |
| `stage` | `land` (this increment) |
| `subject` | `{pr?, sha?, stream?, lane?, gate?, runner?}`; land pairs on `(pr, sha)` |
| `source` | Who observed it: `gh`, `hook`, or `task` |
| `duration_s` | Optional emitter-measured duration (`land.end` from `pr:finish`) |

Emission points in `tasks/py/pr_finish.py`: `land.start` immediately before the
merge section (an already-merged retry records it too) and `land.end` with
`duration_s` after `pr:land` succeeds — or at the stack-parent return, where
`pr:land` is deferred. A failure inside the section raises before `land.end`, so
the start stays unpaired on purpose: the report counts it as `open`. Dry-run
prints `would record ...` and writes nothing. Any emission failure warns and
continues; it can never fail the land.

## Commands

```sh
mise run stream:record --event land.start --stage land --pr 42 --sha <40-char sha>
mise run stream:report                  # tables, trailing 14 days
mise run stream:report --days 7 --json  # schema-validated JSON (schemas/stream_report.schema.json)
```

## Metric definitions

Pairing: within the window `[now - days, now]`, events are sorted by `(ts, seq)`
and each `land.end` closes the earliest open `land.start` with the same subject
(FIFO per subject). Service and wait samples come only from valid pairs
(non-negative duration). Percentiles use linear interpolation between closest
ranks (the numpy default method).

| Metric | Definition |
|---|---|
| `rho_land` | Utilisation of the land stage: `sum(service) / window_seconds`. Above 1.0 means overlapping (parallel) lands, which the overlap counter also reports. |
| `service_p50_s` / `service_p95_s` | Median / 95th percentile of paired `end - start` |
| `wait_p50_s` / `wait_p95_s` | Median / 95th percentile of the inter-service gap `max(0, start_i - previous_end)` over consecutive pairs in start order (first pair excluded; an overlapping start waits 0) |
| `wip_mean` | Time-weighted mean in-flight items: the integral of the open-item count over the window divided by the window length (open starts are held to the window end) |
| `coverage` | `paired / (paired + open + orphan_ends + skewed operations)` for the stage |
| `aggregate_wait_s` | Sum of wait samples; ranks stages for the bottleneck attribution |

The report prints `bottleneck attribution: top-3 stages by aggregate wait`
(only `land` exists today). If a stage's coverage is below 90%, its
rho/wait/service/WIP are excluded (`null` in JSON, `excluded` in tables) with a
named note such as `coverage_below_90pct_land: ... < 90%; ... excluded`.

## Analysis formulas

Little's law, `L = lambda * W`, is the consistency check between WIP, throughput,
and flow time:

- `L` is `wip_mean` (time-weighted, above);
- `lambda` is the completion rate, `paired / window_seconds`;
- `W` is the mean time an item spends in the stage. With only start/end stamps
  the observable flow time is the service time, plus (for items after the first)
  the inter-service gap measured as `wait`.

Two consequences worth remembering when reading the numbers: for a window in
which every start pairs inside the window, the WIP integral equals
`sum(service)`, so `wip_mean == rho` — WIP only rises above rho when starts stay
open (in flight or interrupted). And the true queueing wait — READY to
`land.start` — is not yet observed: `wait` here is the gap since the previous
land ended, i.e. how long the stream sat idle before this land, not how long
this PR queued. The gh join that measures real queue wait is on the roadmap.

## Anomalies

Nothing anomalous is silently dropped; the report counts it and names it in
`notes`:

| Anomaly | Handling |
|---|---|
| `open` starts | No `land.end` in window; counted, held in WIP to the window end |
| `orphan_ends` | End with no earlier open start for its subject; excluded from pairs |
| `out_of_order` | ts decreases along `seq` within a file; pairing uses ts order anyway |
| `future_events` | ts after the window end (clock skew); excluded from pairing |
| `negative_durations` | An end precedes its start (repaired orphan+open pair); excluded |
| `duration_mismatches` | `land.end` `duration_s` disagrees with the ts delta by over 1s; ts wins |
| `invalid_lines` / `invalid_events` | Non-JSON lines, or JSON the event schema rejects; skipped |

## Pitfalls

- **Survivorship.** Pair coverage only sees operations the recorder saw. A land
  that bypassed `pr:finish` (manual merge), or a whole period with a broken
  recorder, is invisible to coverage — which is why the gh hand-replay below,
  not coverage alone, is the correctness check.
- **Timestamp source.** Both stamps are the recorder's local clock. GitHub's
  timestamps are authoritative for land operations: join on `(pr, sha)` before
  trusting second-level conclusions, and treat `future_events` /
  `negative_durations` as clock-skew evidence about the recorder host.
- **Partial sampling.** Pair coverage cannot detect missing *days* (for example
  the period before this instrumentation shipped, inside a 14-day window). Read
  early-window reports as describing the sampled period only.
- **Goodhart.** These numbers must stay advisory. The moment land latency
  becomes a target, emitting `land.start` late (or splitting lands) "improves"
  the metric without improving the stream. `pr:finish` emission is warn-only by
  design, and no gate may consume this report as a pass/fail signal.
- **Small samples.** With a handful of pairs, p95 is one or two observations
  wearing a percentile costume. Prefer the paired count next to every quantile.

## Validating against GitHub

Hand-replay one week before trusting a trend:

1. List the week's merged PRs (`gh pr list --state merged --json
number,mergedAt,headRefOid`) and keep those landed to `main` through
   `pr:finish` as the expected operations (exclude manual merges and
   stack-parent merges).
2. Count the report's paired lands over the same week. Deviation
   `|paired - expected| / expected` must be under 5%; investigate every
   unmatched PR by `(pr, sha)` before tuning anything.
3. For matched pairs, `mergedAt` must fall inside `[land.start, land.end]`
   (the merge happens inside the interval; `land.end` waits for `pr:land`).
   An outside stamp is a timestamp-source investigation, not a metric.

## Roadmap

- **Gate stage**: `gate:slot` acquire/release events with the lane in
  `subject.lane`, so gate wait/service and lane contention join the same report.
- **Stream stage / true queue wait**: join `land.start` to the PR's READY moment
  from GitHub so `wait` measures real queueing, replacing the inter-service gap.
- **Sync stage**: container/VM sync boundaries, so sync joins the attribution.
- **`stream:tune` (proposal-only)**: a future task that prints tuning proposals
  (lane counts, concurrency) from the report. It must never apply changes; the
  owner approves any change it suggests.

Tests are hermetic fixtures (`tests/test_stream_metrics.py`): paired, unpaired,
out-of-order, and clock-skewed logs with hand-computed expectations.
