# Review calibration

Every bot or OpenAI finding dispositioned at merge gets one row here. The
point is the miss rate of our own reviews, not the bot's score. The
`toolchain-sweep` skill runs the loop: a recurring missed class graduates to
its adversarial checklist, then to a deterministic gate on the 5-tier ladder,
and the catch rate is reviewed at each sweep retro.

Classes: `real-missed-by-local` (a real defect our local review missed),
`false-positive` (not a defect), `already-known` (we knew and accepted it),
`local-only-catch` (local review caught what the bots were quiet about).

| PR | Finding | Source | Class | Local review missed? | Disposition |
| --- | --- | --- | --- | --- | --- |
| #680 | F1 TOCTOU: the reviewed artifact could change between scan and consume | OpenAI review | real-missed-by-local | yes | fixed: the reviewer consumes the saved scanned artifact; full SHAs pinned |
| #680 | launch.py:190 filtered by space instead of matching the directory | OpenAI review | real-missed-by-local | yes | fixed: a positive identity match replaces the absence-based filter |
| #680 | argv / active-agent handling | CodeRabbit | real-missed-by-local | yes | documented limitation: kept and documented in the PR |
| #680 | Cross-space identity match | Graphify | real-missed-by-local | yes | fixed: match the whole identity |
| #681 | Claimed SyntaxError on the head | Graphify | false-positive | n/a | rejected: CI was green on the head; no code change |
| KB#200 | P3 findings | SubQ review | local-only-catch | no (local caught it; bots were quiet) | filed and fixed |

## How to add a row

- Add one row per bot/OpenAI finding dispositioned at merge, with the PR, the
  finding (id and `path:line` when available), the source, the class, whether
  the local review missed it, and what happened.
- A `false-positive` row carries the evidence that refuted it (a CI run or a
  code read); a recurring `real-missed-by-local` class graduates to the
  `toolchain-sweep` checklist, then to a `mise run learn:propose` proposal.
