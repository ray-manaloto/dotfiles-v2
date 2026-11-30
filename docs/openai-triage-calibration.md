# OpenAI triage calibration

This page records the evidence behind the Decisions posting floor that the CI advisory reviewer uses in
this repository. Pipeline behaviour is described in the [runbook](openai-pr-pipeline.md).

## Setting

`repo.json` sets `"triage_min_severity": 0.0`. A candidate is posted when its Decisions defect
probability is at least `0.85` (unchanged) and its severity score is at least `0.0` on the zero-based
low-to-critical scale. Before this change the floor was `triage.py`'s default `MIN_SEVERITY = 1.0`, and
the `0.0` to `1.0` range was observed in shadow mode. Repositories without the key, including
knowledge-base-v2, keep the default floor and their own shadow range.

## Evidence

### Historical replay (2026-11-26)

[`tasks/openai/replay/report.md`](../tasks/openai/replay/report.md) graded 148 historical candidates.
At probability `0.85`:

| Severity floor | Selected | Resolved precision (Luna) | Estimated raw recall (Sol re-grade) |
| ---: | ---: | ---: | ---: |
| 1.0 | 2 | — | 1.1% |
| 0.0 | 105 | 96.7% | 83.6% |

Its recommendation was to keep `0.85`, lower the floor to `0.0`, and first validate the volume in shadow
mode.

### Shadow period (2026-11-26 to 2026-11-29)

Every unexpired `openai-review-auto-*` artifact was read: 136 reviewed heads across 116 PRs, all with
completed triage.

| | Floor 1.0 (posted) | Floor 0.0 (posted + shadow) |
| --- | ---: | ---: |
| Findings posted | 2 | 181 |
| Heads with at least one posted finding | 2 of 136 | 88 of 136 |
| PRs with at least one posted finding | 2 of 116 | 75 of 116 |
| Posted findings per head | 0 (134), 1 (2) | 0 (48), 1 (43), 2 (22), 3 (10), 4 (8), 5–6 (4), 10 (1) |

A seeded random sample of 24 of the 179 shadow findings (seed `20261129`) was graded by reading each
claim against the cited code:

| Label | Count |
| --- | ---: |
| Concrete defect in the changed code (often an edge case) | 19 |
| Real but negligible (exotic environment or performance only) | 3 |
| Inconclusive without running the code | 2 |
| Incorrect | 0 |

Examples of shadow findings that were real: a review-report regex that accepted a prefix of the
`Open …` line, a lint allow-marker matched anywhere on the line instead of in a comment, and
`api:spend --doctor --json` returning 1 although the doctor mode documents exit 0.

Two properties held through the period: no shadow finding was labelled incorrect, and the extra
findings are mostly low severity. The floor change adds about 1.3 findings per reviewed head, inside the one advisory comment per head.
It adds no OpenAI requests, because Decisions already scores every candidate.

## Autofix

Posted findings are the only input to `openai-pr-autofix.yml`. The workflow runs only when a
collaborator adds the `autofix` label, and it reserves at most two rounds per PR. In the shadow period,
32 of the 179 shadow findings were on autofix-eligible paths (`autofix_path_pattern`, outside protected
files), on 14 heads across 13 PRs. Lowering the floor makes those PRs eligible for a labelled autofix
run; it never starts one.

## Revisit

Re-check this page when the posted volume per head rises well above the shadow-period mean, when
reviewers start rejecting low-severity comments, or before enabling autofix without the label.
