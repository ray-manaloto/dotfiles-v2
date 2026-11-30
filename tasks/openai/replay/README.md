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
grid and the independent baseline still compare fixed thresholds.

`submit` records the review pipeline revision in `batch.json`
(`pipeline = {sha, digest}`: the commit, plus a content hash of the
`.github/openai-review/` files that feed request construction). Cache-only
`finish` and `regrade` rebuild requests from that pinned revision, materialised
with `git show <sha>:<path>` under `replay-cache/pipeline/<sha>/`, never from the
working tree, so later changes to `review.py` do not break reproduction. If the
pinned commit is missing (a shallow clone), the phase stops and names
`git fetch --unshallow`. A cache submitted before pinning has no `pipeline`
field: rerun with `--pipeline-revision <sha>` (`df86a0d` for the historical
cache); the request digest verifies the choice and the pin is then recorded.
Only the review pipeline files are pinned; a change to the replay code itself
still shows up as a request digest mismatch.

The severity floor is an evaluation parameter, not a request input (Decisions
bodies do not contain it), so it is read from this checkout's live `repo.json`
even under a pin, which can predate `triage_min_severity`. Replay calls the
pinned `triage.select` by its own signature: a revision whose `select` takes
four arguments is called with four and the floor is applied replay-side to the
cached scores. An arity mismatch fails `finish` (`PipelineApiMismatch`) instead
of reading as an unavailable triage, and `finish` also fails when triage was
unavailable for every row that had changed-line candidates.
The committed report was regenerated cache-only (`--pipeline-revision df86a0d`) with the per-repo floor.
