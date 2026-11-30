# Historical review replay

The [retrospective](retro.md) describes each phase. The [report](report.md)
contains the historical results.

The live `prepare`, `submit`, `evidence`, `finish`, and `regrade` phases
check current repository visibility through read-only GitHub API requests.
Pass `--allow-private` if the replay includes any private repository or any
repository with unverified visibility. For phases that send data to OpenAI,
the flag authorizes sending the corresponding patches and evidence.

Cache-only reproduction uses locally saved visibility and receipts without
provider credentials. It still requires `--allow-private` when any saved row
is private or has unverified visibility, as in the historical cache.

```sh
mise run openai:replay:run --allow-private --cached-only regrade
mise run openai:replay:run --allow-private --cached-only finish
```

New Decisions and independent receipts include a fingerprint of the exact
request payload. Unfingerprinted historical receipts are usable only in
cache-only mode. If a payload changes, run the applicable live phase with
`--retry-reserved` to authorize a new reservation under its existing cap.
Previous reservations still count against the cap. Independent summaries
snapshot the proposed and baseline thresholds for report reproduction.

The report's production line uses the floor production posts at for each
replayed repository: dotfiles-v2's `triage_min_severity` from `repo.json`
(`0.0`), and `triage.MIN_SEVERITY` (`1.0`) for knowledge-base-v2, whose own
`repo.json` does not set the key. The line names both floors. The threshold
grid and the independent baseline still compare fixed thresholds. The cached
Batch requests were built by the review prompt as of `df86a0d`, so a
cache-only `finish` on a later checkout stops with "The prepared inputs differ
from the submitted Batch requests." until a live replay refreshes the cache.
The committed report predates the per-repo floor.
